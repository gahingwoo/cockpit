/*
 * Copyright (C) 2026 Jiaxing Hu
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

/* A proxy for org.freedesktop.hostname1.
 *
 * On Linux this is the D-Bus proxy of systemd-hostnamed.  macOS has no
 * hostnamed, so there we return an object with the same surface — the
 * properties, wait(), call() and the "changed" event — backed by scutil:
 *
 *   PrettyHostname  ComputerName (shown in Finder and Sharing settings)
 *   StaticHostname  HostName, or LocalHostName when that is not set
 *   Hostname        what `hostname` reports
 */

import cockpit from "cockpit";
import { is_macos } from "./machine-info.js";

/* Whether HOST (or the current host, if none) runs macOS.  For other hosts
 * we can't use cockpit.info, so ask them. */
/** @type {Record<string, Promise<boolean>>} */
const macos_hosts = {};
/** @param {string | undefined} host */
function host_is_macos(host) {
    if (!host)
        return is_macos();
    if (!(host in macos_hosts))
        macos_hosts[host] = cockpit.spawn(["uname", "-s"], { host, err: "ignore" })
                .then(out => out.trim() === "Darwin", () => false);
    return macos_hosts[host];
}

class MacHostnameProxy {
    /** @param {cockpit.JsonObject} options */
    constructor(options) {
        this.options = options;
        this.valid = false;
        this.client = { close() {} }; // like a cockpit.dbus() proxy
        cockpit.event_target(this);
        this.ready = this.refresh();
    }

    /** @param {string[]} argv
     * @param {cockpit.JsonObject} options */
    spawn(argv, options) {
        const host = /** @type {string | undefined} */ (this.options.host);
        return cockpit.spawn(argv, { ...(host ? { host } : {}), ...options });
    }

    async scutil_get(key) {
        try {
            return (await this.spawn(["scutil", "--get", key], { err: "ignore" })).trim();
        } catch {
            return ""; // "HostName: not set"
        }
    }

    async refresh() {
        const [computer, host, local, current, version] = await Promise.all([
            this.scutil_get("ComputerName"),
            this.scutil_get("HostName"),
            this.scutil_get("LocalHostName"),
            this.spawn(["hostname"], { err: "message" }).then(s => s.trim()),
            this.options.host
                ? this.spawn(["sw_vers", "-productVersion"], { err: "ignore" }).then(s => s.trim(), () => "")
                : Promise.resolve(""),
        ]);
        const pretty = this.options.host
            ? `macOS ${version}`.trim()
            : (cockpit.info.os_release?.PRETTY_NAME || "macOS");
        Object.assign(this, {
            PrettyHostname: computer,
            StaticHostname: host || local,
            Hostname: current,
            OperatingSystemPrettyName: pretty,
            KernelName: "Darwin",
            HardwareVendor: "Apple Inc.",
        });
        this.valid = true;
        this.dispatchEvent("changed", this.data());
    }

    data() {
        const { PrettyHostname, StaticHostname, Hostname, OperatingSystemPrettyName, KernelName, HardwareVendor } = this;
        return { PrettyHostname, StaticHostname, Hostname, OperatingSystemPrettyName, KernelName, HardwareVendor };
    }

    wait(callback) {
        return this.ready.then(() => { if (callback) callback(); });
    }

    async call(method, args) {
        const spawn = argv => this.spawn(argv, { superuser: this.options.superuser || "require", err: "message" });

        if (method === "SetPrettyHostname") {
            await spawn(["scutil", "--set", "ComputerName", args[0]]);
        } else if (method === "SetStaticHostname") {
            const [name] = args;
            if (name) {
                await spawn(["scutil", "--set", "HostName", name]);
                // the Bonjour name is a single label
                await spawn(["scutil", "--set", "LocalHostName", name.split(".")[0]]);
            }
        } else if (method === "SetHostname") {
            await spawn(["scutil", "--set", "HostName", args[0]]);
        } else {
            throw new Error(`hostname1.${method} is not supported on macOS`);
        }
        await this.refresh();
        return [];
    }
}

/** Returns a promise for the proxy.  OPTIONS are passed to cockpit.dbus(),
 * and can name another HOST.
 *
 * @param {cockpit.JsonObject} [options]
 * @returns {Promise<cockpit.DBusProxy>}
 */
export async function hostname1_proxy(options = {}) {
    if (await host_is_macos(/** @type {string | undefined} */ (options.host)))
        return /** @type {cockpit.DBusProxy} */ (/** @type {unknown} */ (new MacHostnameProxy(options)));

    const client = cockpit.dbus('org.freedesktop.hostname1', options);
    return client.proxy('org.freedesktop.hostname1', '/org/freedesktop/hostname1');
}
