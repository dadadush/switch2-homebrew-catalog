"""Refresh the Cheese catalogs from verified GitHub release files."""

import argparse
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
from http.client import HTTPException
from itertools import zip_longest
import json
import os
from pathlib import Path
import re
from struct import unpack_from
from tempfile import TemporaryDirectory, TemporaryFile
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED
from zlib import error as ZlibError


CATALOGS = {"catalog.tsv": "IZSTORE2", "catalog-new.tsv": "IZSTORE3", "catalog-v4.tsv": "IZSTORE4"}
CATALOG_DIR = Path(__file__).resolve().parent.parent / "catalog"
MAX_FILE_BYTES = 128 * 1024 * 1024
ZIP_FEED_LIMIT = 512 * 1024 * 1024
SLUG = r"[A-Za-z0-9_-][A-Za-z0-9._-]*"
RELEASE_URL = re.compile(
    rf"https://github\.com/({SLUG}/{SLUG})/releases/download/({SLUG})/({SLUG})"
)
SHA256 = re.compile(r"[0-9a-f]{64}")
PROJECT_URL = re.compile(rf"https://github\.com/({SLUG}/{SLUG})(?:/.*)?", re.IGNORECASE)
FEATURED_OWNER = "byizmysh"
COMPANION = re.compile(r"asset-([0-9a-f]{64})\.izdata")
VERSION = re.compile(r"([0-9]+(?:\.[0-9]+)*)([-_.A-Za-z][A-Za-z0-9._-]*)?")
USER_AGENT = "switch2-homebrew-catalog"

# Keep the exact build selected in the TSV. These publishers put version
# numbers in their filenames, and their templates match the current builds.
VERSIONED_FILENAMES = {
    "blitbun": "blitbun-{version}.iza",
    "game-vault": "game-vault-v{digits}.nro",
    "iztwins2": "IZtwiNS2-{version}.nro",
    "izps2": "izps2-launcher-{version}.iza",
    "jksv-ns2": "JKSV-NS2-{version}.nro",
    "sdbench": "sdbench-nx2-{version}.zip",
    "scummvm": "scummvm-s2-{version}-default-engines.zip",
    "uzdoom-nx2": "UZDoom-NX2-{version}.zip",
    "nxengine-evo": "Ounce-NXEngine-Evo-{core}.nro",
    "switch2homebrew-store": "Switch2Homebrew-Store-v{version}.nro",
    "vacootube": "vacootube-{version}.iza",
}


class IncompatibleRelease(ValueError):
    """The current catalog entry should be kept."""


@dataclass(frozen=True)
class Build:
    app: tuple[str, ...]
    repository: str
    files: tuple[str, ...]
    url: str

    def lines(self):
        return (
            "\t".join(self.app),
            *([self.repository] if self.repository else []),
            *self.files,
            f"github\t{self.url}",
        )


@dataclass(frozen=True)
class Asset:
    name: str
    size: int
    digest: str
    url: str

    def row(self, name):
        return f"file\t{self.size}\t{self.digest}\t{name}"


def load_catalog(path, header):
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != header:
        raise ValueError(f"{path.name}: expected {header}")
    builds = []
    seen = set()
    cursor = 1
    while cursor < len(lines):
        app = tuple(lines[cursor].split("\t"))
        if len(app) != 8 or app[0] != "app" or not re.fullmatch(r"[a-z0-9_-]{1,47}", app[1]):
            raise ValueError(f"{path.name}:{cursor + 1}: invalid app row")
        app_id, kind = app[1:3]
        # Publisher emits one NRO distribution per app in each release.
        key = (app_id, "nro" if kind == "nro-zip" else kind) if header != "IZSTORE2" else app_id
        kinds = {"iza", "nro", "nro-zip"} if header == "IZSTORE4" else {"iza", "nro"}
        if kind not in kinds or key in seen:
            raise ValueError(f"{path.name}:{cursor + 1}: invalid or duplicate build")
        seen.add(key)
        cursor += 1
        repository = ""
        if cursor < len(lines) and lines[cursor].startswith("repository\t"):
            repository = lines[cursor]
            cursor += 1
        files = []
        while cursor < len(lines) and lines[cursor].startswith("file\t"):
            files.append(lines[cursor])
            cursor += 1
        if kind == "nro-zip":
            if len(files) != 1 or cursor == len(lines) or not lines[cursor].startswith("zip\t"):
                raise ValueError(f"{path.name}: incomplete ZIP metadata for {app_id}")
            files.append(lines[cursor])
            cursor += 1
        if not files or cursor == len(lines) or not lines[cursor].startswith("github\t"):
            raise ValueError(f"{path.name}: incomplete build {app_id}/{kind}")
        builds.append(Build(app, repository, tuple(files), lines[cursor].split("\t", 1)[1]))
        cursor += 1
    return builds


def version_of(tag):
    return re.sub(r"^[vV](?=[0-9])", "", tag)


def newer_version(version, current):
    new, old = VERSION.fullmatch(version), VERSION.fullmatch(current)
    if not new or not old:
        return False
    numbers = zip_longest(new[1].split("."), old[1].split("."), fillvalue="0")
    for left, right in numbers:
        if int(left) != int(right):
            return int(left) > int(right)
    new_suffix, old_suffix = (new[2] or "").lower(), (old[2] or "").lower()
    if not new_suffix and re.match(r"[-_.]?(alpha|beta|pre|rc)([0-9._-]|$)", old_suffix):
        return True
    # For ports with numbered suffixes, compare only within the same series.
    new_parts, old_parts = (re.split(r"([0-9]+)", suffix) for suffix in (new_suffix, old_suffix))
    if new_parts[::2] != old_parts[::2]:
        return False
    return [int(n) for n in new_parts[1::2]] > [int(n) for n in old_parts[1::2]]


def filename_for(app_id, name, current, version):
    template = VERSIONED_FILENAMES.get(app_id)
    if not template:
        return name

    def render(value):
        match = VERSION.fullmatch(value)
        core = match[1] if match else value
        return template.format(version=value, core=core, digits=core.replace(".", ""))

    return render(version) if name == render(current) else name


def read_api(path, token):
    request = Request(
        f"https://api.github.com/{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
    )
    if token:
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urlopen(request, timeout=25) as response:
        return json.load(response)


def github_api(path):
    token = os.environ.get("GH_TOKEN")
    try:
        return read_api(path, token)
    except HTTPError as error:
        with error:
            # An Actions installation token may have access only to this catalog repo.
            needs_public_request = token and (
                error.code == 404
                or (error.code == 403 and b"Resource not accessible by integration" in error.read())
            )
            if not needs_public_request:
                if error.code == 404:
                    return None
                raise
    try:
        return read_api(path, None)
    except HTTPError as error:
        with error:
            if error.code == 404:
                return None
            raise


@cache
def latest_release(project):
    return github_api(f"repos/{project}/releases/latest")


def github_project(build):
    address = PROJECT_URL.fullmatch(build.repository.removeprefix("repository\t"))
    if address:
        return address[1].lower()
    asset = RELEASE_URL.fullmatch(build.url)
    return asset[1].lower() if asset else None


@cache
def repository_stars(project):
    metadata = github_api(f"repos/{project}")
    if metadata is None:
        return -1
    return metadata["stargazers_count"]


def sort_by_stars(builds):
    # Rank each app once so IZA and NRO builds with the same ID stay together.
    rank = {}
    for build in builds:
        app_id, title = build.app[1], build.app[4]
        if app_id in rank:
            continue
        project = github_project(build)
        featured = project is not None and project.split("/", 1)[0] == FEATURED_OWNER
        if featured:
            rank[app_id] = (0, len(rank))
        else:
            stars = repository_stars(project) if project else -1
            rank[app_id] = (1, -stars, title.casefold(), app_id)
    return sorted(builds, key=lambda build: rank[build.app[1]])


def release_asset(raw, project, tag, limit=MAX_FILE_BYTES):
    name = raw["name"]
    size = raw.get("size")
    digest = raw.get("digest") or ""
    url = raw.get("browser_download_url") or ""
    address = RELEASE_URL.fullmatch(url)
    if (
        raw.get("state") != "uploaded"
        or type(size) is not int
        or not 0 < size <= limit
        or not digest.startswith("sha256:")
        or not SHA256.fullmatch(digest[7:])
        or not address
        or len(url) >= 512
        or address[1].lower() != project.lower()
        or address[2] != tag
        or address[3] != name
    ):
        raise IncompatibleRelease(f"invalid metadata for {name}")
    return Asset(name, size, digest[7:], url)


def verified_header(asset, output=None):
    request = Request(asset.url, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=45) as response:
        head = response.read(min(4096, asset.size))
        if output is not None:
            output.write(head)
        digest = sha256(head)
        total = len(head)
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > asset.size:
                break
            digest.update(chunk)
            if output is not None:
                output.write(chunk)
    if total != asset.size or digest.hexdigest() != asset.digest:
        raise IncompatibleRelease(f"size or SHA-256 mismatch for {asset.name}")
    return head


def validate_nro(head):
    if len(head) < 4096 or head[16:20] != b"NRO0":
        raise IncompatibleRelease("invalid NRO header")
    mod, = unpack_from("<I", head, 4)
    if 128 <= mod <= len(head) - 28 and head[mod:mod + 4] == b"MOD0":
        marker = b"OUN0\x02\x00\x00\x00\x01\x00\x00\x00"
        for offset in range(mod + 28, min(len(head), mod + 128) - 11, 4):
            if head[offset:offset + 12] == marker:
                return
    raise IncompatibleRelease("NRO lacks the Switch 2 platform marker")


def iza_companions(head, main, app_id, project, tag, assets, limit=MAX_FILE_BYTES):
    if len(head) < 512 or head[:8] != b"IZSDAPP1":
        raise IncompatibleRelease("expected a raw IZA launcher")
    version, header_size, size, flags = unpack_from("<4I", head, 8)
    if (version not in {1, 2} or header_size != 512 or size != main.size
            or head[24:72].split(b"\0", 1)[0] != app_id.encode("ascii")):
        raise IncompatibleRelease("IZA header or application ID does not match")
    if not flags & 8:
        return []
    count, total = unpack_from("<2I", head, 160)
    companions = sorted(
        (release_asset(raw, project, tag, limit) for raw in assets if COMPANION.fullmatch(raw["name"])),
        key=lambda asset: asset.name,
    )
    if (version != 2 or not 0 < count <= 16 or count != len(companions)
            or len({asset.name for asset in companions}) != count
            or total != sum(asset.size for asset in companions)
            or any(asset.name != f"asset-{asset.digest}.izdata" for asset in companions)):
        raise IncompatibleRelease("IZA companion files do not match the launcher")
    # Match Cheese's canonical asset-list digest from the launcher header.
    rows = [[asset.name, asset.size, asset.digest] for asset in companions]
    manifest = b"iz2s.sd-assets.v1\n" + json.dumps(rows, separators=(",", ":")).encode("ascii")
    if sha256(manifest).digest() != head[368:400]:
        raise IncompatibleRelease("IZA companion manifest digest does not match")
    for asset in companions:
        verified_header(asset)
    return companions


def zip_rows(asset, preferred_member, app_id):
    with TemporaryFile() as temp:
        verified_header(asset, temp)
        with ZipFile(temp) as archive:
            entries = archive.infolist()
            if len(entries) > 32768:
                raise IncompatibleRelease("ZIP contains too many entries")
            members = {}
            for entry in entries:
                name = entry.filename
                while name.startswith("./"):
                    name = name[2:]
                if entry.is_dir() and name in {"", ".", "./"}:
                    continue
                name = name.removesuffix("/")
                parts = name.split("/")
                file_type = (entry.external_attr >> 16) & 0o170000
                if (not name.isascii() or len(name) >= 256 or len(parts) > 24
                        or any(not part or part.endswith((".", " ")) for part in parts)
                        or re.search(r'[\\:*?"<>|~\x00-\x1f\x7f]', name)
                        or re.search(r'(?:^|/)(?:con|aux|prn|nul|com\d|lpt\d)(?=\.|/|$)', name, re.I)
                        or entry.file_size > ZIP_FEED_LIMIT or entry.flag_bits & 1
                        or file_type not in {0, 0o040000 if entry.is_dir() else 0o100000}
                        or entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                        or name.lower() in members):
                    raise IncompatibleRelease(f"unsupported ZIP entry: {name}")
                members[name.lower()] = (name, entry)
            nros = [(name, entry) for name, entry in members.values()
                    if name.lower().endswith(".nro") and not entry.is_dir() and not name.startswith("__MACOSX/")]
            if len(nros) != 1:
                nros = [pair for pair in nros if pair[0] == preferred_member]
            if len(nros) != 1:
                raise IncompatibleRelease("select one Switch 2 NRO inside the ZIP")
            name, launcher = nros[0]
            prefix = name[:name.rfind("/") + 1]
            for path, entry in members.values():
                leaf = path.rsplit("/", 1)[-1].lower()
                if (not entry.is_dir() and not path.startswith((prefix, "__MACOSX/"))
                        and not leaf.startswith(("readme", "license", "copying")) and leaf != ".ds_store"):
                    raise IncompatibleRelease("ZIP requires files outside the app folder")
                if path == name or not path.startswith(prefix):
                    continue
                relative = path[len(prefix):]
                top = relative.split("/", 1)[0].lower()
                if (top.startswith((".izstore", ".izcheese", ".store-")) or
                        top in {"launcher.iza", "launcher.nro", f"{app_id}.nro"}):
                    raise IncompatibleRelease("ZIP entry conflicts with the installed launcher or metadata")
                parent = path
                while "/" in parent:
                    parent = parent.rsplit("/", 1)[0]
                    existing = members.get(parent.lower())
                    if existing and not existing[1].is_dir():
                        raise IncompatibleRelease("ZIP file is also used as a directory")
            with archive.open(launcher) as stream:
                head = stream.read(4096)
                validate_nro(head)
                digest = sha256(head)
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
            return (f"file\t{launcher.file_size}\t{digest.hexdigest()}\tlauncher.nro",
                    f"zip\t{asset.size}\t{asset.digest}\t{name}")


@cache
def find_update(build, zip_feed=False):
    app_id, kind, current = build.app[1:4]
    address = RELEASE_URL.fullmatch(build.url)
    extension = "zip" if kind == "nro-zip" else kind
    if not address or not address[3].lower().endswith(f".{extension}"):
        print(f"Keeping {app_id}/{kind}: unsupported download URL.")
        return build
    project, old_tag, old_name = address.groups()
    release = latest_release(project)
    # These Switch 2 ports currently publish their binaries as prereleases.
    preview_port = zip_feed and project.lower() in {"netfreak25/scummvm-s2", "ac1dburnz/melonds-switch2"}
    if not release and preview_port:
        releases = github_api(f"repos/{project}/releases?per_page=10") or []
        release = next((item for item in releases if not item["draft"]), None)
    if not release or release.get("draft") or (release.get("prerelease") and not preview_port):
        print(f"Keeping {app_id}/{kind}: no published stable release.")
        return build
    tag = release.get("tag_name") or ""
    version = version_of(tag)
    if not re.fullmatch(SLUG, tag) or len(version) >= 24:
        print(f"Keeping {app_id}/{kind}: unsupported release tag.")
        return build
    if tag != old_tag and not (
        newer_version(version, current) and newer_version(version, version_of(old_tag))
    ):
        print(f"Keeping {app_id}/{kind}: {tag} does not supersede {old_tag}.")
        return build
    name = filename_for(app_id, old_name, version_of(old_tag), version)
    assets = release["assets"]
    new_kind = kind
    if zip_feed and kind in {"nro", "nro-zip"} and app_id != "iz2s-cheese":
        candidates = [asset for asset in assets if asset["name"].lower().endswith(".nro")]
        # GMCA.nro is the first-generation Switch build. The publisher names
        # the Switch 2 binary GMCA-switch2.nro, including inside the ZIP.
        if project.lower() == "thcolin/gamepad-media-center-aggregator":
            candidates = [asset for asset in candidates if asset["name"].lower() != "gmca.nro"]
        new_kind = "nro" if candidates else "nro-zip"
        if not candidates:
            candidates = [asset for asset in assets if asset["name"].lower().endswith(".zip")]
        matches = [asset for asset in candidates if asset["name"] == name]
        # An edition continues tracking its specific asset when a release ships
        # multiple platforms or editions. A missing edition must not silently
        # turn into another build of the same upstream app.
        pinned_edition = app_id in {"pkforge", "pkforge-animated", "cemu-nx", "scummvm", "yataidon"}
        if not matches and (not pinned_edition or new_kind != kind):
            matches = candidates
    else:
        matches = [asset for asset in assets if asset["name"] == name]
    if len(matches) != 1:
        print(f"Keeping {app_id}/{kind}: {tag} does not have a unique {name}.")
        return build
    try:
        limit = ZIP_FEED_LIMIT if zip_feed else MAX_FILE_BYTES
        main = release_asset(matches[0], project, tag, limit)
        if new_kind == "nro-zip":
            previous = build.files[-1].split("\t") if kind == "nro-zip" else []
            if (main.url == build.url and len(previous) == 4 and
                    previous[1:3] == [str(main.size), main.digest]):
                return build
            files = zip_rows(main, previous[-1] if previous else None, app_id)
        else:
            launcher = main.row(f"launcher.{new_kind}")
            if main.url == build.url and launcher == build.files[0]:
                return build
            head = verified_header(main)
            companions = []
            if new_kind == "nro":
                validate_nro(head)
            else:
                companions = iza_companions(head, main, app_id, project, tag, assets, limit)
            files = (launcher, *(asset.row(asset.name) for asset in companions))
    except (IncompatibleRelease, OSError, HTTPException, BadZipFile, EOFError, ZlibError) as error:
        print(f"Keeping {app_id}/{kind}: {error}")
        return build
    if zip_feed and tag == "latest":
        # Rolling releases reuse the URL. Give each uploaded build a numeric
        # version so Cheese can put changed packages in its Updates list.
        stamp = matches[0].get("updated_at", "")
        match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z", stamp)
        if match:
            version = ".".join(match.groups()[:3]) + "." + "".join(match.groups()[3:])
    app = (*build.app[:2], new_kind, version, *build.app[4:])
    return Build(app, build.repository, files, main.url)


def refresh_catalogs(directory, dry_run, sort_only=False):
    catalogs = {name: load_catalog(directory / name, header) for name, header in CATALOGS.items()}
    changes = {}
    for name, builds in catalogs.items():
        updated = []
        for build in builds:
            app_id, kind, version = build.app[1:4]
            # Moader needs a matching resident and backend. The legacy Cheese
            # self-updater requires its original companion asset.
            if sort_only or app_id == "moader" or (app_id == "iz2s-cheese" and name == "catalog.tsv"):
                updated.append(build)
                continue
            candidate = find_update(build, CATALOGS[name] == "IZSTORE4")
            if candidate != build:
                print(f"{name}: {app_id}/{kind} {version} -> {candidate.app[3]}")
            updated.append(candidate)
        try:
            updated = sort_by_stars(updated)
        except (OSError, HTTPException, ValueError, KeyError) as error:
            if sort_only:
                raise
            print(f"{name}: keeping current order because GitHub stars could not be fetched ({error}).")
        if updated != builds:
            changes[name] = "\n".join([CATALOGS[name], *(line for build in updated for line in build.lines())]) + "\n"
    if changes and not dry_run:
        with TemporaryDirectory(dir=directory) as staging:
            for name, content in changes.items():
                (Path(staging) / name).write_text(content, encoding="utf-8")
            for name in changes:
                (Path(staging) / name).replace(directory / name)
    print(f"Checked releases for {latest_release.cache_info().misses} GitHub repositories "
          f"and star counts for {repository_stars.cache_info().misses} repositories. "
          f"{len(changes)} catalog files {'would change' if dry_run else 'changed'}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Check releases without changing any catalog")
    parser.add_argument("--sort-only", action="store_true", help="Sort the current entries without checking for new releases")
    args = parser.parse_args()
    refresh_catalogs(CATALOG_DIR, args.dry_run, args.sort_only)


if __name__ == "__main__":
    main()
