/*
 * Copyright (C) 2026 Jiaxing Hu
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

/* A client for org.freedesktop.timedate1.
 *
 * On Linux this is the D-Bus client of systemd-timedated.  macOS has no
 * timedated, so there we return an object with the parts of the client and
 * proxy API that ServerTime uses, backed by:
 *
 *   Timezone     the target of /etc/localtime
 *   NTP          systemsetup -getusingnetworktime (needs admin access)
 *   SetTime      GNU date -s (coreutils come first in our PATH on macOS)
 *   SetTimezone  systemsetup -settimezone
 *   SetNTP       systemsetup -setusingnetworktime
 */

import cockpit from "cockpit";
import { is_macos } from "./machine-info.js";

const PATH = "/org/freedesktop/timedate1";
const IFACE = "org.freedesktop.timedate1";

class MacTimedateProxy {
    /** @param {MacTimedateClient} client */
    constructor(client) {
        this.client = client;
        this.path = PATH;
        this.iface = IFACE;
        this.valid = false;
        /** @type {string | undefined} */
        this.Timezone = undefined;
        /** @type {boolean | undefined} */
        this.NTP = undefined;
        this.CanNTP = true;
        /** @type {boolean | undefined} */
        this.NTPSynchronized = undefined;
        cockpit.event_target(this);
        this.ready = this.refresh();
    }

    async refresh() {
        const [timezone, ntp] = await Promise.all([
            this.client.spawn(["readlink", "/etc/localtime"], { err: "ignore" })
                    .then(link => link.trim().replace(/^.*\/zoneinfo\//, ""), () => undefined),
            this.client.spawn(["systemsetup", "-getusingnetworktime"], { err: "ignore", superuser: "try" })
                    .then(out => /: On/.test(out) ? true : /: Off/.test(out) ? false : undefined,
                          () => undefined),
        ]);
        this.Timezone = timezone;
        this.NTP = ntp;
        // timed doesn't tell whether it is synchronized; don't warn when it is on
        this.NTPSynchronized = ntp;
        this.valid = true;
        /** @type {any} */ (this).dispatchEvent("changed");
    }

    /** @param {(() => void) | undefined} callback */
    wait(callback) {
        return this.ready.then(() => { if (callback) callback(); });
    }

    /**
     * @param {string} method
     * @param {any[]} args
     */
    async call(method, args) {
        /** @param {string[]} argv */
        const spawn = argv => this.client.spawn(argv, { superuser: "require", err: "message" });

        if (method === "SetTime") {
            const [usec, relative] = args;
            const seconds = Math.round((relative ? Date.now() * 1000 + usec : usec) / 1000000);
            await spawn(["date", "-s", "@" + seconds]);
        } else if (method === "SetTimezone") {
            await spawn(["systemsetup", "-settimezone", args[0]]);
        } else if (method === "SetNTP") {
            await spawn(["systemsetup", "-setusingnetworktime", args[0] ? "on" : "off"]);
            this.client.signal("PropertiesChanged", [IFACE, { NTP: { v: args[0] } }, []]);
        } else {
            throw new Error(`timedate1.${method} is not supported on macOS`);
        }
        await this.refresh();
        return [];
    }
}

class MacTimedateClient {
    /** @param {cockpit.JsonObject} options */
    constructor(options) {
        this.options = options;
        /** @type {((path: string, iface: string, member: string, args: any[]) => void)[]} */
        this.subscribers = [];
        /** @type {MacTimedateProxy | null} */
        this.timedate = null;
    }

    /**
     * @param {string[]} argv
     * @param {cockpit.JsonObject} options
     */
    spawn(argv, options) {
        const host = /** @type {string | undefined} */ (this.options.host);
        return cockpit.spawn(argv, { ...(host ? { host } : {}), ...options });
    }

    proxy() {
        if (!this.timedate)
            this.timedate = new MacTimedateProxy(this);
        return this.timedate;
    }

    /**
     * @param {any} _match
     * @param {(path: string, iface: string, member: string, args: any[]) => void} callback
     */
    subscribe(_match, callback) {
        this.subscribers.push(callback);
        return { remove: () => { this.subscribers = this.subscribers.filter(s => s !== callback) } };
    }

    /**
     * @param {string} member
     * @param {any[]} args
     */
    signal(member, args) {
        for (const callback of this.subscribers)
            callback(PATH, "org.freedesktop.DBus.Properties", member, args);
    }

    /** Only org.freedesktop.DBus.Properties.Get of our own properties
     *
     * @param {string} _path
     * @param {string} iface
     * @param {string} method
     * @param {any[]} args
     */
    async call(_path, iface, method, args) {
        const proxy = this.proxy();
        await proxy.ready;
        if (iface !== "org.freedesktop.DBus.Properties" || method !== "Get")
            throw new Error(`${iface}.${method} is not supported on macOS`);
        const value = /** @type {Record<string, any>} */ (proxy)[args[1]];
        if (value === undefined)
            throw Object.assign(new Error("unknown property"), { name: "org.freedesktop.DBus.Error.UnknownProperty" });
        return [{ v: value }];
    }

    /** @param {Record<string, Record<string, Record<string, any>>>} data */
    notify(data) {
        const props = data[PATH]?.[IFACE];
        if (props && this.timedate) {
            Object.assign(this.timedate, props);
            /** @type {any} */ (this.timedate).dispatchEvent("changed");
        }
    }

    close() {
        this.subscribers = [];
    }
}

/** Returns a promise for the client.  OPTIONS are passed to cockpit.dbus().
 *
 * @param {cockpit.JsonObject} [options]
 * @returns {Promise<cockpit.DBusClient>}
 */
export async function timedate1_client(options = {}) {
    if (await is_macos())
        return /** @type {cockpit.DBusClient} */ (/** @type {unknown} */ (new MacTimedateClient(options)));
    return cockpit.dbus(IFACE, options);
}

/** The time zones that can be set
 *
 * @returns {Promise<string[]>}
 */
export async function list_timezones() {
    const output = (await is_macos())
        // systemsetup -listtimezones needs admin access; Python's list comes from the same tzdata
        ? await cockpit.spawn(["python3", "-c", "import zoneinfo; print('\\n'.join(sorted(zoneinfo.available_timezones())))"],
                              { err: "message" })
        : await cockpit.spawn(["/usr/bin/timedatectl", "list-timezones"]);
    return output.split('\n').filter(tz => tz !== "" && !tz.startsWith("posix") && !tz.startsWith("right/"));
}
