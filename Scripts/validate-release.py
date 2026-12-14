#!/usr/bin/env python3

"""Verify the staged Sparkle feed and assets, then list the files to upload."""

import base64
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET


SPARKLE = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"
FEED_SIGNATURE = rb"<!-- sparkle-signatures:\nedSignature: ([A-Za-z0-9+/=]+)\nlength: ([0-9]+)\n-->\n\Z"
# DER SubjectPublicKeyInfo header for an RFC 8410 Ed25519 key.
ED25519_HEADER = bytes.fromhex("302a300506032b6570032100")


class SparkleVerifier:
    def __init__(self, scratch, public_key):
        key = base64.b64decode(public_key, validate=True)
        if len(key) != 32:
            raise ValueError("Expected a 32-byte Sparkle Ed25519 public key.")
        self.key = scratch / "key.der"
        self.key.write_bytes(ED25519_HEADER + key)
        self.signature = scratch / "signature"
        self.feed_content = scratch / "feed-content"
        self.installer_manifest = scratch / "installer.sha256"

    def verify(self, file, signature):
        signature_bytes = base64.b64decode(signature, validate=True)
        if len(signature_bytes) != 64:
            raise ValueError(f"Invalid Ed25519 signature for {file.name}.")
        self.signature.write_bytes(signature_bytes)
        result = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER", "-inkey", str(self.key),
             "-rawin", "-in", str(file), "-sigfile", str(self.signature)],
            capture_output=True, check=False,
        )
        if result.returncode:
            raise ValueError(f"Signature verification failed for {file.name}.")

    def installer(self, files, name):
        # Authenticate the notarized image together with its exact feed and source marker.
        if files[name].stat().st_size == 0:
            raise ValueError("The DMG installer is empty.")
        self.installer_manifest.write_text("".join(
            f"{hashlib.sha256(files[asset].read_bytes()).hexdigest()}  {asset}\n"
            for asset in (name, "appcast.xml", "source-commit.txt")
        ), encoding="ascii")
        self.verify(self.installer_manifest, files["installer.sig"].read_text(encoding="ascii").strip())

    def feed(self, file, version):
        data = file.read_bytes()
        signing_block = re.search(FEED_SIGNATURE, data)
        if signing_block is None or signing_block.start() != int(signing_block[2]):
            raise ValueError("Invalid Sparkle feed signing block.")
        content = data[:signing_block.start()]
        self.feed_content.write_bytes(content)
        self.verify(self.feed_content, signing_block[1])
        items = ET.fromstring(content).findall("./channel/item")
        if len(items) != 1 or items[0].findtext(f"{SPARKLE}shortVersionString") != version:
            raise ValueError(f"Expected one appcast entry for version {version}.")
        build = items[0].findtext(f"{SPARKLE}version", "")
        if not re.fullmatch(r"[1-9][0-9]*", build):
            raise ValueError("Invalid Sparkle build number.")
        return items[0], build


def release_body(item, source_commit):
    descriptions = item.findall("description")
    if len(descriptions) != 1 or descriptions[0].get(SPARKLE + "format") != "markdown":
        raise ValueError("Expected a single embedded Markdown description.")
    notes = (descriptions[0].text or "").strip()
    if not re.search(r"^- .*?[\u3400-\u9fff]", notes, re.MULTILINE) or re.search(r"[<>]|Source commit:", notes):
        raise ValueError("Missing or invalid Chinese release notes.")
    # Keep the provenance line usable by the source workflow, but out of the rendered notes.
    return f"{notes}\n\n<!--\nSource commit: {source_commit}\n-->\n"


def validate(stage, prefix, version, previous_version, previous_feed, verifier, notes_path):
    if stage.is_symlink() or not stage.is_dir():
        raise ValueError("Expected a staged release directory.")
    files = {file.name: file for file in stage.iterdir()}
    if any(file.is_symlink() or not file.is_file() for file in files.values()):
        raise ValueError("Release staging must contain only regular files.")

    marker = files["source-commit.txt"].read_bytes()
    if not re.fullmatch(rb"[0-9a-f]{40}\n?", marker):
        raise ValueError("Invalid source commit marker.")

    previous_build = None
    if previous_version:
        if tuple(map(int, version.split("."))) <= tuple(map(int, previous_version.split("."))):
            raise ValueError("The new version must be newer than the current stable version.")
        _, previous_build = verifier.feed(previous_feed, previous_version)

    item, build = verifier.feed(files["appcast.xml"], version)
    if previous_build and int(build) <= int(previous_build):
        raise ValueError("The new Sparkle build number must increase.")

    full = item.findall("enclosure")
    deltas = item.findall(f"{SPARKLE}deltas/enclosure")
    if len(full) != 1 or len(deltas) != int(previous_build is not None):
        raise ValueError("Expected one full archive and, after the first release, one delta.")
    assets = {f"Dory-{version}.zip": full[0]}
    if previous_build:
        delta = deltas[0]
        if delta.get(f"{SPARKLE}deltaFrom") != previous_build:
            raise ValueError("The delta must update from the current stable build.")
        # Sparkle names deltas after the destination app. Build 950 renamed DoryUI.app.
        app_name = "Dory" if int(build) >= 950 else "DoryUI"
        assets[f"{app_name}{build}-{previous_build}.delta"] = delta

    installer = f"Dory-{version}.dmg"
    if files.keys() != {"source-commit.txt", "appcast.xml", installer, "installer.sig", *assets}:
        raise ValueError("Unexpected staged release asset set.")
    verifier.installer(files, installer)
    for name, enclosure in assets.items():
        asset = files[name]
        if enclosure.attrib["url"] != f"{prefix}/{name}":
            raise ValueError(f"Invalid download URL for {name}.")
        length = asset.stat().st_size
        if length < 1 or int(enclosure.attrib["length"]) != length:
            raise ValueError(f"Incorrect appcast length for {name}.")
        verifier.verify(asset, enclosure.attrib[f"{SPARKLE}edSignature"])

    commit = marker.decode().strip()
    notes_path.write_text(release_body(item, commit), encoding="utf-8")
    print(commit)
    print(installer, "appcast.xml", *assets, sep="\n")


if __name__ == "__main__":
    try:
        stage, prefix, version, previous_version, previous_feed, notes_path = sys.argv[1:]
        with TemporaryDirectory() as scratch:
            verifier = SparkleVerifier(Path(scratch), os.environ["DORY_UPDATE_PUBLIC_KEY"])
            validate(Path(stage), prefix, version, previous_version, Path(previous_feed), verifier, Path(notes_path))
    except (ET.ParseError, KeyError, OSError, ValueError) as error:
        sys.exit(f"Invalid staged release: {error}")
