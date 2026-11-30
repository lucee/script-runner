#!/usr/bin/env python3
"""Resolve a Lucee jar from Maven Central, then maven.lucee-services.com.

Query format (same as the old update-provider queries): PREFIX/CHANNEL/VARIANT
  PREFIX   major or major.minor, e.g. 7, 7.1, 8.0
  CHANNEL  stable (no qualifier), snapshot, rc, beta, alpha, all
  VARIANT  jar (plain jar), light, zero

An exact version may be passed instead, optionally with a light- or zero- prefix
(e.g. 7.0.1.100, light-5.4.2.17).
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

CENTRAL = "https://repo1.maven.org/maven2"
SERVICES = "https://maven.lucee-services.com"
UA = "lucee-script-runner"
GROUP_PATH = "org/lucee/lucee"
METADATA_TTL = 600  # seconds


def open_url(url: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=timeout)


def cache_dir() -> str:
    return os.environ.get(
        "LUCEE_MAVEN_METADATA_CACHE",
        os.path.join(tempfile.gettempdir(), "lucee-maven-metadata-cache"),
    )


def cache_path(repo: str) -> str:
    safe = repo.replace("https://", "").replace("http://", "").replace("/", "_")
    return os.path.join(cache_dir(), safe + ".xml")


def fetch_versions(repo: str) -> list[str]:
    url = f"{repo.rstrip('/')}/{GROUP_PATH}/maven-metadata.xml"
    path = cache_path(repo)
    now = time.time()
    if os.path.isfile(path) and now - os.path.getmtime(path) < METADATA_TTL:
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            data = b""
    else:
        data = b""
    if not data:
        try:
            with open_url(url) as resp:
                data = resp.read()
        except Exception as e:
            print(f"warning: could not read {url}: {e}", file=sys.stderr)
            return []
        try:
            os.makedirs(cache_dir(), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except OSError:
            pass
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        print(f"warning: invalid metadata from {url}: {e}", file=sys.stderr)
        return []
    return [v.text.strip() for v in root.findall(".//version") if v.text and v.text.strip()]


def split_version(ver: str):
    base, sep, qual = ver.partition("-")
    parts = base.split(".")
    if len(parts) < 3 or len(parts) > 4 or not all(p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts] + [0] * (4 - len(parts))
    if not sep:
        rank = 100
        qual = ""
    elif qual == "SNAPSHOT":
        rank = 0
    elif qual == "BETA":
        rank = 50
    else:
        # RC, ALPHA and any other qualifier
        rank = 75
    return tuple(nums) + (rank, qual)


def version_key(ver: str):
    parsed = split_version(ver)
    return parsed if parsed is not None else (0, 0, 0, 0, -1, ver)


def prefix_matches(ver: str, prefix: str) -> bool:
    base = ver.split("-", 1)[0]
    return base == prefix or base.startswith(prefix + ".")


def channel_matches(ver: str, channel: str) -> bool:
    channel = channel.lower()
    qual = ver.partition("-")[2]
    if channel == "all":
        return True
    if channel == "stable":
        return qual == ""
    if channel in ("snapshot", "rc", "beta", "alpha"):
        return qual.upper() == channel.upper()
    return False


def variant_bits(variant: str):
    variant = (variant or "jar").lower()
    if variant in ("jar", "all", ""):
        return "", "lucee-{ver}.jar"
    if variant == "light":
        return "-light", "lucee-light-{ver}.jar"
    if variant == "zero":
        return "-zero", "lucee-zero-{ver}.jar"
    raise SystemExit(f"Unknown variant [{variant}], expected jar, light or zero")


def parse_exact(spec: str):
    s = spec.strip()
    if s.startswith("lucee-") and s.endswith(".jar"):
        s = s[len("lucee-"):-4]
    variant = "jar"
    if s.startswith("light-"):
        variant = "light"
        s = s[6:]
    elif s.startswith("zero-"):
        variant = "zero"
        s = s[5:]
    if split_version(s) is None:
        return None
    return s, variant


def resolve_query(query: str, versions: list[str]) -> tuple[str, str]:
    parts = query.split("/")
    if len(parts) != 3:
        raise SystemExit(f"Query must be PREFIX/CHANNEL/VARIANT, got [{query}]")
    prefix, channel, variant = parts
    matched = [
        v
        for v in versions
        if prefix_matches(v, prefix) and channel_matches(v, channel) and split_version(v)
    ]
    if not matched:
        raise SystemExit(f"No Lucee version found in Maven for query [{query}]")
    matched.sort(key=version_key)
    return matched[-1], variant


def maven_url(repo: str, version: str, variant: str) -> str:
    classifier, _ = variant_bits(variant)
    return f"{repo.rstrip('/')}/{GROUP_PATH}/{version}/lucee-{version}{classifier}.jar"


def filename_for(version: str, variant: str) -> str:
    _, pattern = variant_bits(variant)
    return pattern.format(ver=version)


def repos(version: str | None = None) -> list[str]:
    extra = os.environ.get("LUCEE_MAVEN_URL", "").rstrip("/")
    if version and "SNAPSHOT" in version:
        out = [SERVICES, CENTRAL]
    else:
        out = [CENTRAL, SERVICES]
    if extra and extra not in out:
        out.append(extra)
    return out


def all_versions(repo_list: list[str]) -> list[str]:
    seen = set()
    out = []
    for repo in repo_list:
        for v in fetch_versions(repo):
            if v not in seen:
                seen.add(v)
                out.append(v)
    return out


def download_to(url: str, dest: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True)
    tmp = dest + ".partial"
    try:
        with open_url(url, timeout=120) as resp:
            with open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    f.write(chunk)
        with open(tmp, "rb") as f:
            magic = f.read(4)
        if magic[:2] != b"PK":
            raise RuntimeError(f"{url} did not return a jar")
        os.replace(tmp, dest)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def first_available(version: str, variant: str, repo_list: list[str], dest: str | None = None) -> str:
    last_err = None
    for repo in repo_list:
        url = maven_url(repo, version, variant)
        try:
            if dest:
                print(f"Downloading {url}", file=sys.stderr)
                download_to(url, dest)
            else:
                req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    if not (200 <= getattr(resp, "status", 200) < 400):
                        continue
            return url
        except Exception as e:
            last_err = e
            continue
    raise SystemExit(f"Jar for {version} ({variant}) not found in {repo_list}: {last_err}")


def write_properties(path: str, filename: str, url: str, version: str, variant: str) -> None:
    # Ant property files are ISO-8859-1 / unicode escapes; these values are ASCII.
    spec = f"{variant}-{version}" if variant in ("light", "zero") else version
    with open(path, "w", encoding="ascii") as f:
        f.write(f"luceeFilename={filename}\n")
        f.write(f"luceeVersionUrl={url}\n")
        f.write(f"useLuceeVersion={spec}\n")
        f.write(f"luceeResolvedVersion={version}\n")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--query", help="PREFIX/CHANNEL/VARIANT, e.g. 7.1/snapshot/jar")
    p.add_argument("--version", help="exact version, optionally light- or zero- prefixed")
    p.add_argument("--filename", action="store_true", help="print only the jar file name")
    p.add_argument("--url", action="store_true", help="print a jar URL that is available")
    p.add_argument("--download", metavar="PATH", help="download the jar to PATH")
    p.add_argument("--properties-file", metavar="PATH", help="write Ant properties to PATH")
    args = p.parse_args(argv)
    if bool(args.query) == bool(args.version):
        raise SystemExit("Pass exactly one of --query or --version")
    if args.version:
        parsed = parse_exact(args.version)
        if not parsed:
            raise SystemExit(f"Not a Lucee version: [{args.version}]")
        version, variant = parsed
        repo_list = repos(version)
    else:
        repo_list = repos()
        version, variant = resolve_query(args.query, all_versions(repo_list))
        repo_list = repos(version)
    name = filename_for(version, variant)
    url = None
    if args.url or args.download:
        url = first_available(version, variant, repo_list, dest=args.download)
    if args.properties_file:
        if url is None:
            # Prefer services for snapshots so Ant has a reasonable default URL;
            # download still tries every repo if this one 404s.
            url = maven_url(repos(version)[0], version, variant)
        write_properties(args.properties_file, name, url, version, variant)
    if args.url:
        print(url)
    elif args.filename:
        print(name)
    elif not args.download and not args.properties_file:
        print(f"{name}\t{maven_url(repos(version)[0], version, variant)}\t{version}")
    elif args.download and not args.properties_file and not args.url:
        print(name)


if __name__ == "__main__":
    main()
