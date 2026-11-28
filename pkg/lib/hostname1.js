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

async function scutil_get(key) {
    try {
        return (await cockpit.spawn(["scutil", "--get", key], { err: "ignore" })).trim();
    } catch {
        return ""; // "HostName: not set"
    }
}

class MacHostnameProxy {
    constructor(options) {
        this.options = options;
        this.valid = false;
        cockpit.event_target(this);
        this.ready = this.refresh();
    }

    async refresh() {
        const [computer, host, local, current] = await Promise.all([
            scutil_get("ComputerName"),
            scutil_get("HostName"),
            scutil_get("LocalHostName"),
            cockpit.spawn(["hostname"], { err: "message" }).then(s => s.trim()),
        ]);
        const os = cockpit.info.os_release || {};
        Object.assign(this, {
            PrettyHostname: computer,
            StaticHostname: host || local,
            Hostname: current,
            OperatingSystemPrettyName: os.PRETTY_NAME || "macOS",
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
        const spawn = argv => cockpit.spawn(argv, { superuser: this.options.superuser || "require", err: "message" });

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

/* Returns a promise for the proxy.  OPTIONS are passed to cockpit.dbus().
 *
 * @param {cockpit.JsonObject} [options]
 * @returns {Promise<cockpit.DBusProxy>}
 */
export async function hostname1_proxy(options = {}) {
    if (await is_macos())
        return /** @type {cockpit.DBusProxy} */ (/** @type {unknown} */ (new MacHostnameProxy(options)));

    const client = cockpit.dbus('org.freedesktop.hostname1', options);
    return client.proxy('org.freedesktop.hostname1', '/org/freedesktop/hostname1');
}
