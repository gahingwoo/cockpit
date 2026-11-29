/*
 * Copyright (C) 2026 Jiaxing Hu
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

/* Software updates on macOS: the system's own updates from softwareupdate(8),
 * and packages from Homebrew, if it is installed.
 *
 * Package IDs say where an update comes from: "macos:<label>",
 * "brew-formula:<name>" or "brew-cask:<name>".
 *
 * Homebrew refuses to run as root, so it runs as the logged in user;
 * softwareupdate needs root to install.
 */

import cockpit from 'cockpit';

import {
    History, InstallProgressCB, MissingPackages, PackageManager, PackageManagerName, ProgressCB,
    RunningUpdate, Severity, TransactionExitStatus, Update, UpdateDetail, UpdateError,
    UpdateProgressHandlers, UpdateProgressType,
} from './packagemanager-abstract';

const _ = cockpit.gettext;

// Refreshing is an explicit step: don't let every brew command fetch the index
const BREW_ENV = ["HOMEBREW_NO_AUTO_UPDATE=1", "HOMEBREW_NO_ENV_HINTS=1", "HOMEBREW_NO_ANALYTICS=1"];

interface SoftwareUpdate {
    label: string;
    title: string;
    version: string;
    size_kib: number;
    recommended: boolean;
    restart: boolean;
}

interface BrewOutdated {
    name: string;
    installed_versions: string[];
    current_version: string;
    pinned: boolean;
}

/* `softwareupdate --list` prints (<tab> is a tab):
 *
 *   * Label: macOS 27.2.1-26B131
 *   <tab>Title: macOS 27.2.1, Version: 27.2.1, Size: 17362949KiB, Recommended: YES, Action: restart,
 */
export function parse_softwareupdate(text: string): SoftwareUpdate[] {
    const updates: SoftwareUpdate[] = [];
    const re = /^\* Label: (.+)\n\s*Title: (.*?), Version: (.*?), Size: (\d+)KiB, Recommended: (YES|NO),(?: Action: (\w+),)?/gm;
    for (const match of text.matchAll(re)) {
        updates.push({
            label: match[1].trim(),
            title: match[2],
            version: match[3],
            size_kib: Number(match[4]),
            recommended: match[5] === "YES",
            restart: match[6] === "restart" || match[6] === "shut down",
        });
    }
    return updates;
}

type TextSpawnOptions = cockpit.SpawnOptions & { binary?: false };

function spawn(argv: string[], options: TextSpawnOptions = {}) {
    return cockpit.spawn(argv, { err: "message", ...options });
}

function brew(args: string[]) {
    return spawn(["brew", ...args], { environ: BREW_ENV });
}

async function have_brew(): Promise<boolean> {
    try {
        await spawn(["brew", "--version"], { err: "ignore", environ: BREW_ENV });
        return true;
    } catch {
        return false;
    }
}

function message(exc: unknown): string {
    return (exc as { message?: string }).message || String(exc);
}

/* Splits command output into lines for a log.  Progress lines like
 * "Downloading: 45.30%", which softwareupdate redraws with \r, go to
 * ON_PERCENTAGE when that is given, and into the log only every 10%. */
export class OutputLines {
    on_line: (line: string) => void;
    on_percentage: ((percentage: number) => void) | undefined;
    buffer = "";
    logged_tens = -1;

    constructor(on_line: (line: string) => void, on_percentage?: (percentage: number) => void) {
        this.on_line = on_line;
        this.on_percentage = on_percentage;
    }

    take(text: string) {
        // the last of what was redrawn
        const line = text.split("\r").filter(part => part.trim())
                .pop();
        if (!line)
            return;
        const progress = line.match(/(\d+(?:\.\d+)?)%\s*$/);
        if (progress && this.on_percentage) {
            const percentage = Math.min(100, Number(progress[1]));
            this.on_percentage(percentage);
            if (Math.floor(percentage / 10) === this.logged_tens)
                return;
            this.logged_tens = Math.floor(percentage / 10);
        }
        this.on_line(line.trimEnd());
    }

    feed(data: string) {
        this.buffer += data;
        const lines = this.buffer.split("\n");
        this.buffer = lines.pop() || "";
        lines.forEach(line => this.take(line));
        // a progress line that is redrawn without ever ending
        if (this.on_percentage && this.buffer.includes("\r")) {
            const parts = this.buffer.split("\r");
            this.buffer = parts.pop() || "";
            this.take(parts.join("\r"));
        }
    }

    end() {
        this.take(this.buffer);
        this.buffer = "";
    }
}

/* The output of the commands that install updates, for the update log; the
 * last lines also go into the error when a command fails */
class OutputLog {
    on_log: ((line: string) => void) | undefined;
    tail: string[] = [];

    constructor(on_log?: (line: string) => void) {
        this.on_log = on_log;
    }

    line(text: string) {
        this.tail = [...this.tail, text].slice(-20);
        this.on_log?.(text);
    }

    async run(argv: string[], options: TextSpawnOptions, on_percentage?: (percentage: number) => void) {
        const lines = new OutputLines(line => this.line(line), on_percentage);
        try {
            await cockpit.spawn(argv, { ...options, err: "out" })
                    .stream(data => { lines.feed(data) });
            lines.end();
        } catch (exc) {
            lines.end();
            const problem = (exc as cockpit.BasicError).problem;
            if (problem === "access-denied" || problem === "authentication-failed")
                this.line(_("Installing macOS updates needs administrative access."));
            else if (problem)
                this.line(message(exc));
            else
                this.line(cockpit.format(_("$0 failed with exit code $1"), argv[0],
                                         (exc as cockpit.ProcessError).exit_status));
            throw new UpdateError(this.tail);
        }
    }
}

export class MacOSManager implements PackageManager {
    name = PackageManagerName.MACOS;

    async macos_updates(): Promise<SoftwareUpdate[]> {
        // --no-scan: what the last check found.  This still counts as a check
        // for softwareupdate's last check time, but installs nothing.
        const out = await spawn(["softwareupdate", "--list", "--no-scan"], { err: "ignore" });
        return parse_softwareupdate(out);
    }

    async brew_outdated(): Promise<{ formulae: BrewOutdated[], casks: BrewOutdated[] }> {
        if (!await have_brew())
            return { formulae: [], casks: [] };
        return JSON.parse(await brew(["outdated", "--json=v2"]));
    }

    async brew_info(names: string[], cask: boolean): Promise<Record<string, { desc: string, homepage: string }>> {
        if (names.length === 0)
            return {};
        try {
            const info = JSON.parse(await brew(["info", "--json=v2", cask ? "--cask" : "--formula", ...names]));
            const result: Record<string, { desc: string, homepage: string }> = {};
            for (const item of cask ? info.casks : info.formulae)
                result[cask ? item.token : item.name] = { desc: item.desc || "", homepage: item.homepage || "" };
            return result;
        } catch (exc) {
            console.warn("brew info failed:", message(exc));
            return {};
        }
    }

    async get_updates<T extends boolean>(detail: T, _progress_cb?: ProgressCB): Promise<T extends true ? UpdateDetail[] : Update[]> {
        const [system, brew_outdated] = await Promise.all([this.macos_updates(), this.brew_outdated()]);

        const updates: UpdateDetail[] = system.map(u => ({
            id: "macos:" + u.label,
            name: u.title,
            origin: _("macOS"),
            version: u.version,
            arch: "",
            severity: u.recommended ? Severity.IMPORTANT : Severity.NONE,
            summary: u.restart ? cockpit.format("$0 (requires a restart)", u.title) : u.title,
            description: cockpit.format("$0, $1", u.title, cockpit.format_bytes(u.size_kib * 1024)),
            markdown: false,
            bug_urls: [],
            cve_urls: [],
            vendor_urls: [],
        }));

        const formulae = brew_outdated.formulae.filter(f => !f.pinned);
        const casks = brew_outdated.casks.filter(c => !c.pinned);
        const [formula_info, cask_info] = detail
            ? await Promise.all([this.brew_info(formulae.map(f => f.name), false),
                this.brew_info(casks.map(c => c.name), true)])
            : [{}, {}] as Record<string, { desc: string, homepage: string }>[];

        for (const [kind, list, info] of [["formula", formulae, formula_info], ["cask", casks, cask_info]] as const) {
            for (const pkg of list) {
                const desc = info[pkg.name]?.desc || "";
                const homepage = info[pkg.name]?.homepage;
                updates.push({
                    id: `brew-${kind}:${pkg.name}`,
                    name: pkg.name,
                    origin: _("Homebrew"),
                    version: pkg.current_version,
                    arch: "",
                    severity: Severity.NONE,
                    summary: desc,
                    description: cockpit.format("Homebrew $0, $1 → $2. $3", kind, pkg.installed_versions.join(", "),
                                                pkg.current_version, desc),
                    markdown: false,
                    bug_urls: [],
                    cve_urls: [],
                    vendor_urls: homepage ? [homepage] : [],
                });
            }
        }

        return updates as T extends true ? UpdateDetail[] : Update[];
    }

    async refresh(_force: boolean, progress_cb?: ProgressCB): Promise<void> {
        progress_cb?.({ waiting: false, cancel: null, percentage: 0 });
        // asks Apple for new updates; doesn't install anything
        await spawn(["softwareupdate", "--list"], { err: "ignore" }).catch(() => {});
        progress_cb?.({ waiting: false, cancel: null, percentage: 50 });
        if (await have_brew())
            await spawn(["brew", "update"], { environ: ["HOMEBREW_NO_ENV_HINTS=1", "HOMEBREW_NO_ANALYTICS=1"] });
        progress_cb?.({ waiting: false, cancel: null, percentage: 100 });
    }

    async update_packages(updates: Update[] | UpdateDetail[], handlers: UpdateProgressHandlers): Promise<TransactionExitStatus> {
        const by_kind = (prefix: string) => updates.filter(u => u.id.startsWith(prefix));
        const brew_updates = [...by_kind("brew-formula:"), ...by_kind("brew-cask:")];
        const labels = by_kind("macos:");

        // One Homebrew package at a time: that is what the progress counts,
        // and stopping between two of them leaves nothing half done.  The
        // macOS update weighs as much as all of them together.
        const macos_units = labels.length ? Math.max(1, brew_updates.length) : 0;
        const total = brew_updates.length + macos_units;
        const notify_progress = (done: number) => handlers.on_notify({ percentage: Math.floor(100 * done / total) });

        // the page starts listening once this returns its promise
        await Promise.resolve();

        const log = new OutputLog(handlers.on_log);
        let stop = false;
        const cancel = () => {
            stop = true;
            log.line(_("Stopping after the current package"));
            handlers.on_notify({ cancel: null });
        };

        for (const [i, u] of brew_updates.entries()) {
            if (stop)
                return TransactionExitStatus.CANCELLED;
            const [kind, name] = u.id.slice("brew-".length).split(":");
            handlers.on_package(UpdateProgressType.UPDATING, { name, epoch: "0", version: u.version, release: "", arch: "" });
            handlers.on_notify({ cancel });
            notify_progress(i);
            log.line(`$ brew upgrade --${kind} ${name}`);
            await log.run(["brew", "upgrade", "--" + kind, name], { environ: [...BREW_ENV, "HOMEBREW_NO_COLOR=1"] });
        }

        if (labels.length) {
            if (stop)
                return TransactionExitStatus.CANCELLED;
            // softwareupdate can't be stopped safely once it installs
            handlers.on_notify({ cancel: null });
            for (const u of labels)
                handlers.on_package(UpdateProgressType.UPDATING, { name: u.name, epoch: "0", version: u.version, release: "", arch: "" });
            const argv = ["softwareupdate", "--install", ...labels.map(u => u.id.slice("macos:".length)), "--agree-to-license"];
            log.line("$ " + argv.join(" "));
            await log.run(argv, { superuser: "require" }, percentage => {
                handlers.on_notify({
                    percentage: Math.floor(100 * (brew_updates.length + macos_units * percentage / 100) / total)
                });
            });
        }

        notify_progress(total);
        return TransactionExitStatus.SUCCESS;
    }

    async get_running_update(_handlers: UpdateProgressHandlers): Promise<RunningUpdate | null> {
        return null;
    }

    async get_backend(): Promise<string> {
        return "macos";
    }

    /* Seconds since the less recent of the last check for macOS updates and
     * the last Homebrew update, or -1 if unknown */
    async get_last_refresh_time(): Promise<number> {
        const times: number[] = [];
        try {
            const date = await spawn(["defaults", "read", "/Library/Preferences/com.apple.SoftwareUpdate",
                "LastSuccessfulDate"], { err: "ignore" });
            // "2026-11-28 19:23:02 +0000"
            const parsed = Date.parse(date.trim().replace(" ", "T").replace(" +0000", "Z"));
            if (!Number.isNaN(parsed))
                times.push(parsed / 1000);
        } catch {
            // never checked
        }
        if (await have_brew()) {
            try {
                const repo = (await brew(["--repository"])).trim();
                // the BSD stat: GNU coreutils come first in our PATH on macOS
                times.push(Number((await spawn(["/usr/bin/stat", "-f", "%m", repo + "/.git/FETCH_HEAD"],
                                               { err: "ignore" })).trim()));
            } catch {
                // never updated
            }
        }
        if (times.length === 0)
            return -1;
        return Math.max(0, Math.floor(Date.now() / 1000 - Math.min(...times)));
    }

    async get_history(): Promise<History[]> {
        return [];
    }

    /* Installing packages for other pages goes through Homebrew */

    async is_installed(pkgnames: string[]): Promise<boolean> {
        try {
            await brew(["list", "--versions", ...pkgnames]);
            return true;
        } catch {
            return false;
        }
    }

    async is_available(_pkgnames: string[]): Promise<boolean> {
        // the updates page asks about coreutils to see whether OS updates
        // are available at all; macOS updates always are
        return true;
    }

    async check_missing_packages(pkgnames: string[], _progress_cb?: ProgressCB): Promise<MissingPackages> {
        const missing: string[] = [];
        for (const name of pkgnames)
            if (!await this.is_installed([name]))
                missing.push(name);
        return {
            missing_names: missing,
            missing_ids: missing,
            unavailable_names: [],
            extra_names: [],
            remove_names: [],
            download_size: 0,
        };
    }

    async install_missing_packages(data: MissingPackages, _progress_cb?: InstallProgressCB): Promise<void> {
        await this.install_packages(data.missing_ids);
    }

    async install_packages(pkgnames: string[], _progress_cb?: ProgressCB): Promise<void> {
        if (pkgnames.length)
            await brew(["install", ...pkgnames]);
    }

    async remove_packages(pkgnames: string[], _progress_cb?: ProgressCB): Promise<void> {
        if (pkgnames.length)
            await brew(["uninstall", ...pkgnames]);
    }

    async find_file_packages(_files: string[], _progress_cb?: ProgressCB): Promise<string[]> {
        return [];
    }
}
