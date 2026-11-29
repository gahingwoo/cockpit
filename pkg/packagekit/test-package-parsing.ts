/*
 * Copyright (C) 2026 Red Hat, Inc.
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

import QUnit from "qunit-tests";

import { nevraToPackage } from "_internal/dnf5daemon";
import { OutputLines, parse_softwareupdate } from "_internal/macos";
import { packageIdToPackage } from "_internal/packagekit";
import type { Package } from "_internal/packagemanager-abstract";

QUnit.test("parse_softwareupdate", function (assert) {
    const text = "Software Update Tool\n\nFinding available software\n" +
        "Software Update found the following new or updated software:\n" +
        "* Label: macOS 27.2.1-26B131\n" +
        "\tTitle: macOS 27.2.1, Version: 27.2.1, Size: 17362949KiB, Recommended: YES, Action: restart,\n" +
        "* Label: Safari19.2\n" +
        "\tTitle: Safari, Version: 19.2, Size: 120000KiB, Recommended: NO,\n";
    assert.deepEqual(parse_softwareupdate(text), [
        { label: "macOS 27.2.1-26B131", title: "macOS 27.2.1", version: "27.2.1", size_kib: 17362949, recommended: true, restart: true },
        { label: "Safari19.2", title: "Safari", version: "19.2", size_kib: 120000, recommended: false, restart: false },
    ]);
    assert.deepEqual(parse_softwareupdate("No new software available.\n"), []);
});

QUnit.test("OutputLines", function (assert) {
    const lines: string[] = [];
    const percentages: number[] = [];
    const out = new OutputLines(line => lines.push(line), percentage => percentages.push(percentage));
    // lines may come in pieces; progress is redrawn with \r
    out.feed("Downloading macOS 27.2.1\nDownl");
    out.feed("oading: 1.00%\rDownloading: 5.50%\rDownloading: 12.00%\r");
    out.feed("Downloading: 47.25%\nDownloading: 100.00%\n");
    out.feed("Done.");
    out.end();
    // only the last of what was redrawn counts
    assert.deepEqual(lines, ["Downloading macOS 27.2.1", "Downloading: 12.00%",
        "Downloading: 47.25%", "Downloading: 100.00%", "Done."]);
    assert.deepEqual(percentages, [12, 47.25, 100]);

    // into the log only every 10%
    const few: string[] = [];
    const steps = new OutputLines(line => few.push(line), () => {});
    steps.feed("Installing: 1%\nInstalling: 4%\nInstalling: 11%\nInstalling: 19%\nInstalling: 20%\n");
    assert.deepEqual(few, ["Installing: 1%", "Installing: 11%", "Installing: 20%"]);

    // without a percentage callback, everything is a line
    const plain: string[] = [];
    const brew = new OutputLines(line => plain.push(line));
    brew.feed("==> Upgrading jq\n  1.7 -> 1.8\n\n==> Pouring jq--1.8.arm64_sequoia.bottle.tar.gz\n");
    brew.end();
    assert.deepEqual(plain, ["==> Upgrading jq", "  1.7 -> 1.8", "==> Pouring jq--1.8.arm64_sequoia.bottle.tar.gz"]);
});

QUnit.test("nevraToPackage", function (assert) {
    const checks: [string, Package | null][] = [
        // dnf5daemon signals use the full NEVRA, which always includes the epoch
        ["vanilla-0:1.0-2.noarch",
            { name: "vanilla", epoch: "0", version: "1.0", release: "2", arch: "noarch" }],
        ["kernel-core-0:7.3.0-0.rc7.58.fc46.x86_64",
            { name: "kernel-core", epoch: "0", version: "7.3.0", release: "0.rc7.58.fc46", arch: "x86_64" }],
        // non-zero epoch, and a name containing dashes
        ["perl-Foo-Bar-2:1.2-3.fc44.noarch",
            { name: "perl-Foo-Bar", epoch: "2", version: "1.2", release: "3.fc44", arch: "noarch" }],
        // NEVRA without an epoch
        ["glibc-2.40-1.fc41.i686",
            { name: "glibc", epoch: "0", version: "2.40", release: "1.fc41", arch: "i686" }],
        // not a NEVRA, e.g. a repository download description
        ["updates-testing", null],
        ["", null],
    ];

    for (const [nevra, expected] of checks)
        assert.deepEqual(nevraToPackage(nevra), expected, `nevraToPackage("${nevra}")`);
});

QUnit.test("packageIdToPackage", function (assert) {
    const checks: [string, Package][] = [
        // rpm: PackageKit's dnf5 backend omits a zero epoch
        ["vanilla;1.0-2;noarch;updates",
            { name: "vanilla", epoch: "0", version: "1.0", release: "2", arch: "noarch" }],
        ["perl-Foo-Bar;2:1.2-3.fc44;noarch;installed:fedora",
            { name: "perl-Foo-Bar", epoch: "2", version: "1.2", release: "3.fc44", arch: "noarch" }],
        // an explicit zero epoch
        ["vanilla;0:1.0-2;noarch;updates",
            { name: "vanilla", epoch: "0", version: "1.0", release: "2", arch: "noarch" }],
        // Debian: epoch and revision
        ["bash;1:5.2-1ubuntu1;amd64;jammy",
            { name: "bash", epoch: "1", version: "5.2", release: "1ubuntu1", arch: "amd64" }],
        // Debian: hyphens in upstream_version, split at the last hyphen
        ["foo;1.0-beta-3;amd64;unstable",
            { name: "foo", epoch: "0", version: "1.0-beta", release: "3", arch: "amd64" }],
        // Debian native package without a revision
        ["base-files;13build1;amd64;",
            { name: "base-files", epoch: "0", version: "13build1", release: "", arch: "amd64" }],
        // missing data field
        ["vanilla;1.0-2;noarch",
            { name: "vanilla", epoch: "0", version: "1.0", release: "2", arch: "noarch" }],
    ];

    for (const [packageId, expected] of checks)
        assert.deepEqual(packageIdToPackage(packageId), expected, `packageIdToPackage("${packageId}")`);
});

QUnit.start();
