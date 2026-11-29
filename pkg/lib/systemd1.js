/*
 * Copyright (C) 2026 Jiaxing Hu
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

/* A D-Bus client for org.freedesktop.systemd1.
 *
 * On Linux this is cockpit.dbus().  macOS has launchd instead of systemd, so
 * there we return an object with the parts of the client that the Services
 * page uses — call(), subscribe() and wait() — which shows launchd jobs as
 * service units:
 *
 *   <label>.service      a job, from its plist
 *   active/running       launchd runs it (it has a PID)
 *   failed               not running, and its last exit status wasn't 0
 *   enabled/disabled     `launchctl print-disabled`; RunAtLoad or KeepAlive
 *                        jobs are enabled, others static (started on demand)
 *
 * Starting and stopping is `launchctl kickstart` and `kill`; enabling and
 * disabling is `launchctl enable`/`disable` with `bootstrap`/`bootout`.
 */

import cockpit from "cockpit";
import * as python from "python";
import { is_macos } from "./machine-info.js";
import launchd_units_py from "./launchd-units.py";

const _ = cockpit.gettext;

const BUS_NAME = "org.freedesktop.systemd1";
const O_MANAGER = "/org/freedesktop/systemd1";
const I_MANAGER = "org.freedesktop.systemd1.Manager";
const I_PROPS = "org.freedesktop.DBus.Properties";
const I_UNIT = "org.freedesktop.systemd1.Unit";
const I_SERVICE = "org.freedesktop.systemd1.Service";
const I_TIMER = "org.freedesktop.systemd1.Timer";
const I_SOCKET = "org.freedesktop.systemd1.Socket";
const I_PATH = "org.freedesktop.systemd1.Path";
const MAX_UINT64 = 2 ** 64 - 1;

/**
 * @typedef {{ label: string, path: string, program: string, arguments: string[], run_at_load: boolean,
 *             keep_alive: boolean | "conditional", disabled: boolean, loaded: boolean, pid: number | null, started: number,
 *             status: number, failed: boolean, protected: boolean, start_interval: number, calendar: string[],
 *             next_elapse: number, listen: [string, string][], paths: [string, string][] }} Job
 * @typedef {"service" | "timer" | "socket" | "path"} Kind
 * @typedef {{ job: Job, kind: Kind, Id: string, Names: string[], Description: string, LoadState: string,
 *             ActiveState: string, SubState: string, UnitFileState: string, FragmentPath: string, path: string,
 *             Triggers: string[], TriggeredBy: string[] }} Unit
 * @typedef {(path: string, iface: string, member: string, args: any[]) => void} SignalCallback
 */

/** systemd's object path escaping
 * @param {string} id */
function unit_path(id) {
    const escaped = Array.from(new TextEncoder().encode(id))
            .map(c => /[A-Za-z0-9]/.test(String.fromCharCode(c)) ? String.fromCharCode(c) : "_" + c.toString(16).padStart(2, "0"))
            .join("");
    return O_MANAGER + "/unit/" + escaped;
}

const variant = (/** @type {string} */ t, /** @type {any} */ v) => ({ t, v });

/* like the errors of cockpit.dbus() calls */
/** @param {string} name @param {string} message */
function dbus_error(name, message) {
    return Object.assign(new Error(message), { name, problem: null });
}

class MacSystemdClient {
    /** @param {cockpit.JsonObject} options */
    constructor(options) {
        this.owner = options.bus === "session" ? "user" : "system";
        /** @type {cockpit.SuperuserMode | undefined} */
        this.superuser = this.owner === "system" ? "require" : undefined;
        /** @type {Record<string, Unit>} */
        this.units = {}; // path → unit
        /** @type {{ match: cockpit.JsonObject, callback: SignalCallback }[]} */
        this.subscriptions = [];
        /** @type {string} */
        this.domain = "";
        this.ready = this.scan();
    }

    async scan() {
        const out = await python.spawn(launchd_units_py, [this.owner], { err: "message" });
        /** @type {{ domain: string, jobs: Job[] }} */
        const { domain, jobs } = JSON.parse(out);
        this.domain = domain;
        /** @type {Record<string, Unit>} */
        const units = {};
        for (const job of jobs) {
            /* What makes launchd start a job is part of the job, not units of
             * their own.  Show them as the units that do that in systemd. */
            /** @type {Kind[]} */
            const triggers = [];
            if (job.calendar.length || job.start_interval)
                triggers.push("timer");
            if (job.listen.length)
                triggers.push("socket");
            if (job.paths.length)
                triggers.push("path");

            const service = job.label + ".service";
            const watching = job.loaded && !job.disabled;
            // like in systemd, a service that something else starts is static
            const service_state = job.run_at_load || job.keep_alive ? "enabled" : "static";
            for (const kind of /** @type {Kind[]} */ (["service", ...triggers])) {
                const id = job.label + "." + kind;
                /** @type {[string, string]} */
                let state;
                if (kind === "service")
                    state = job.pid ? ["active", "running"] : (job.failed ? ["failed", "failed"] : ["inactive", "dead"]);
                else
                    state = watching ? ["active", kind === "socket" ? "listening" : "waiting"] : ["inactive", "dead"];
                const unit = {
                    job,
                    kind,
                    Id: id,
                    Names: [id],
                    // launchd jobs have no description: the label is what people know a job
                    // by; timers, sockets and paths are named after what they are
                    Description: kind === "service" ? job.label : id,
                    LoadState: "loaded",
                    ActiveState: state[0],
                    SubState: state[1],
                    UnitFileState: job.disabled ? "disabled" : (kind === "service" ? service_state : "enabled"),
                    FragmentPath: job.path,
                    path: unit_path(id),
                    Triggers: kind === "service" ? [] : [service],
                    TriggeredBy: kind === "service" ? triggers.map(t => job.label + "." + t) : [],
                };
                units[unit.path] = unit;
            }
        }
        const changed = Object.values(units).filter(u => {
            const old = this.units[u.path];
            return old && (old.ActiveState !== u.ActiveState || old.UnitFileState !== u.UnitFileState);
        });
        this.units = units;
        return changed;
    }

    /** @param {string} name */
    unit_by_name(name) {
        const units = Object.values(this.units);
        return units.find(u => u.Id === name) || units.find(u => u.kind === "service" && u.job.label === name);
    }

    /** @param {Unit} unit @returns {Record<string, { t: string, v: any }>} */
    unit_properties(unit) {
        /** @type {string[]} */
        const strv = [];
        return {
            Id: variant("s", unit.Id),
            Names: variant("as", unit.Names),
            Description: variant("s", unit.Description),
            LoadState: variant("s", unit.LoadState),
            ActiveState: variant("s", unit.ActiveState),
            SubState: variant("s", unit.SubState),
            UnitFileState: variant("s", unit.UnitFileState),
            UnitFilePreset: variant("s", ""),
            FragmentPath: variant("s", unit.FragmentPath),
            SourcePath: variant("s", ""),
            Following: variant("s", ""),
            CanStart: variant("b", !unit.job.protected),
            CanStop: variant("b", !unit.job.protected),
            // even root can't change these jobs
            RefuseManualStart: variant("b", unit.job.protected),
            RefuseManualStop: variant("b", unit.job.protected),
            RefuseManualReason: variant("s", unit.job.protected ? _("Protected by System Integrity Protection") : ""),
            CanReload: variant("b", false),
            CanIsolate: variant("b", false),
            ActiveEnterTimestamp: variant("t", unit.job.started * 1000000),
            InactiveEnterTimestamp: variant("t", 0),
            StateChangeTimestamp: variant("t", unit.job.started * 1000000),
            LoadError: variant("(ss)", ["", ""]),
            Conditions: variant("a(sbbsi)", []),
            Asserts: variant("a(sbbsi)", []),
            MemoryCurrent: variant("t", MAX_UINT64),
            Requires: variant("as", strv),
            Requisite: variant("as", strv),
            Wants: variant("as", strv),
            BindsTo: variant("as", strv),
            PartOf: variant("as", strv),
            RequiredBy: variant("as", strv),
            RequisiteOf: variant("as", strv),
            WantedBy: variant("as", strv),
            BoundBy: variant("as", strv),
            ConsistsOf: variant("as", strv),
            Conflicts: variant("as", strv),
            ConflictedBy: variant("as", strv),
            Before: variant("as", strv),
            After: variant("as", strv),
            OnFailure: variant("as", strv),
            Triggers: variant("as", unit.Triggers),
            TriggeredBy: variant("as", unit.TriggeredBy),
            PropagatesReloadTo: variant("as", strv),
            ReloadPropagatedFrom: variant("as", strv),
            JoinsNamespaceOf: variant("as", strv),
        };
    }

    /** @param {Unit} unit @returns {Record<string, { t: string, v: any }>} */
    service_properties(unit) {
        const args = unit.job.arguments.length ? unit.job.arguments : [unit.job.program];
        return {
            ExecStart: variant("a(sasbttttuii)", [[unit.job.program, args, false, 0, 0, 0, 0, 0, 0, 0]]),
            MainPID: variant("u", unit.job.pid || 0),
            ExecMainStatus: variant("i", unit.job.status),
            Result: variant("s", unit.ActiveState === "failed" ? "exit-code" : "success"),
        };
    }

    /** @param {Unit} unit @returns {Record<string, { t: string, v: any }>} */
    trigger_properties(unit) {
        const job = unit.job;
        const usec = (/** @type {number} */ seconds) => seconds * 1000000;
        switch (unit.kind) {
        case "timer":
            return {
                Unit: variant("s", job.label + ".service"),
                TimersCalendar: variant("a(sst)", job.calendar.map(spec => ["OnCalendar", spec, usec(job.next_elapse)])),
                TimersMonotonic: variant("a(stt)", job.start_interval
                    ? [["OnUnitActiveUSec", usec(job.start_interval), 0]]
                    : []),
                NextElapseUSecRealtime: variant("t", usec(job.next_elapse)),
                NextElapseUSecMonotonic: variant("t", 0),
                // launchd doesn't say when it last started a job that isn't running
                LastTriggerUSec: variant("t", usec(job.started)),
                LastTriggerUSecMonotonic: variant("t", 0),
                Result: variant("s", "success"),
            };
        case "socket":
            return { Listen: variant("a(ss)", job.listen), Result: variant("s", "success") };
        case "path":
            return { Unit: variant("s", job.label + ".service"), Paths: variant("a(ss)", job.paths), Result: variant("s", "success") };
        default:
            return {};
        }
    }

    /** @param {Unit} unit */
    list_unit(unit) {
        return [unit.Id, unit.Description, unit.LoadState, unit.ActiveState, unit.SubState, "", unit.path, 0, "", "/"];
    }

    /** @param {string[]} args */
    launchctl(args) {
        return cockpit.spawn(["launchctl", ...args], { superuser: this.superuser, err: "message" });
    }

    /** @param {string} name @param {"start" | "stop" | "restart" | "enable" | "disable"} action */
    async unit_action(name, action) {
        const unit = this.unit_by_name(name);
        if (!unit)
            throw dbus_error("org.freedesktop.systemd1.NoSuchUnit", `Unit ${name} not found.`);
        if (unit.job.protected)
            throw dbus_error("org.freedesktop.DBus.Error.AccessDenied",
                             cockpit.format(_("$0 is protected by System Integrity Protection."), unit.job.label));
        const target = `${this.domain}/${unit.job.label}`;
        const quietly = (/** @type {Promise<string>} */ promise) =>
            promise.catch(ex => console.debug("launchctl:", ex.message));

        // starting and stopping a timer, socket or path unit means: watch or don't
        if (unit.kind !== "service" && (action === "start" || action === "stop" || action === "restart")) {
            if (action !== "start")
                await quietly(this.launchctl(["bootout", target]));
            if (action !== "stop")
                await this.launchctl(["bootstrap", this.domain, unit.job.path]);
            return;
        }

        switch (action) {
        case "start":
            if (!unit.job.loaded)
                await quietly(this.launchctl(["bootstrap", this.domain, unit.job.path]));
            await this.launchctl(["kickstart", target]);
            break;
        case "restart":
            await this.launchctl(["kickstart", "-k", target]);
            break;
        case "stop":
            await this.launchctl(["kill", "SIGTERM", target]);
            break;
        case "enable":
            await this.launchctl(["enable", target]);
            await quietly(this.launchctl(["bootstrap", this.domain, unit.job.path])); // already loaded
            break;
        case "disable":
            await this.launchctl(["disable", target]);
            await quietly(this.launchctl(["bootout", target])); // not loaded
            break;
        }
    }

    /** @param {string} member @param {string} path @param {any[]} args */
    emit(member, path, args) {
        for (const { match, callback } of this.subscriptions) {
            if ((!match.member || match.member === member) && (!match.path || match.path === path))
                callback(path, member === "PropertiesChanged" ? I_PROPS : I_MANAGER, member, args);
        }
    }

    async refresh() {
        const changed = await this.scan();
        for (const unit of changed) {
            this.emit("PropertiesChanged", unit.path, [I_UNIT, {
                ActiveState: variant("s", unit.ActiveState),
                SubState: variant("s", unit.SubState),
                UnitFileState: variant("s", unit.UnitFileState),
            }, []]);
        }
    }

    /** @param {string} path @param {string} iface @param {string} method @param {any} args */
    async call(path, iface, method, args) {
        await this.ready;

        if (iface === I_PROPS) {
            const unit = this.units[path];
            if (!unit)
                throw dbus_error("org.freedesktop.DBus.Error.UnknownObject", `Unknown object '${path}'.`);
            /** @type {Record<string, { t: string, v: any }>} */
            let props = {};
            if (args[0] === I_UNIT)
                props = this.unit_properties(unit);
            else if (args[0] === I_SERVICE && unit.kind === "service")
                props = this.service_properties(unit);
            else if ([I_TIMER, I_SOCKET, I_PATH].includes(args[0]))
                props = this.trigger_properties(unit);
            if (method === "GetAll")
                return [props];
            if (method === "Get" && args[1] in props)
                return [props[args[1]]];
            throw dbus_error("org.freedesktop.DBus.Error.UnknownProperty", `Unknown property ${args[1]}`);
        }

        const units = Object.values(this.units);
        switch (method) {
        case "Subscribe":
        case "Unsubscribe":
        case "ResetFailedUnit":
            return [];
        case "ListUnits":
            return [units.filter(u => u.job.loaded).map(u => this.list_unit(u))];
        case "ListUnitsFiltered":
            return [units.filter(u => u.job.loaded && args[0].includes(u.ActiveState)).map(u => this.list_unit(u))];
        case "ListUnitFiles":
            // the Services page takes the unit name from the file name
            return [units.map(u => [u.FragmentPath.replace(/[^/]*$/, u.Id), u.UnitFileState])];
        case "LoadUnit":
        case "GetUnit": {
            const unit = this.unit_by_name(args[0]);
            if (!unit)
                throw dbus_error("org.freedesktop.systemd1.NoSuchUnit", `Unit ${args[0]} not found.`);
            return [unit.path];
        }
        case "Reload":
            this.emit("Reloading", O_MANAGER, [true]);
            await this.refresh();
            this.emit("Reloading", O_MANAGER, [false]);
            return [];
        case "StartUnit":
        case "StopUnit":
        case "RestartUnit":
        case "ReloadOrRestartUnit":
        case "TryRestartUnit": {
            const action = method === "StartUnit" ? "start" : method === "StopUnit" ? "stop" : "restart";
            await this.unit_action(args[0], action);
            await this.refresh();
            return ["/org/freedesktop/systemd1/job/0"];
        }
        case "EnableUnitFiles":
        case "UnmaskUnitFiles":
        case "DisableUnitFiles":
        case "MaskUnitFiles": {
            const action = method === "EnableUnitFiles" || method === "UnmaskUnitFiles" ? "enable" : "disable";
            for (const name of args[0])
                await this.unit_action(name, action);
            await this.refresh();
            return method === "EnableUnitFiles" ? [true, []] : [[]];
        }
        default:
            throw dbus_error("org.freedesktop.DBus.Error.UnknownMethod", `${iface}.${method} is not supported on macOS`);
        }
    }

    /** @param {cockpit.JsonObject} match @param {SignalCallback} callback */
    subscribe(match, callback) {
        const subscription = { match, callback };
        this.subscriptions.push(subscription);
        return { remove: () => { this.subscriptions = this.subscriptions.filter(s => s !== subscription) } };
    }

    /** @param {(() => void)=} callback */
    wait(callback) {
        return this.ready.then(() => { if (callback) callback(); });
    }

    close() {
        this.subscriptions = [];
    }
}

/* A client that becomes cockpit.dbus(), or the launchd one on macOS, once
 * we know which.  The Services page creates its clients when it loads. */
class Systemd1Client {
    /** @param {cockpit.JsonObject} options */
    constructor(options) {
        /** @type {any} */
        this.target = null;
        this.ready = is_macos().then(mac => {
            this.target = mac ? new MacSystemdClient(options) : cockpit.dbus(BUS_NAME, options);
        });
    }

    /**
     * @param {string} path
     * @param {string} iface
     * @param {string} method
     * @param {any[] | null} args
     * @param {cockpit.JsonObject=} options
     */
    call(path, iface, method, args, options) {
        return this.ready.then(() => this.target.call(path, iface, method, args, options));
    }

    /** @param {cockpit.JsonObject} match @param {SignalCallback} callback */
    subscribe(match, callback) {
        /** @type {{ remove: () => void } | null} */
        let subscription = null;
        let removed = false;
        this.ready.then(() => {
            if (!removed)
                subscription = this.target.subscribe(match, callback);
        });
        return {
            remove: () => {
                removed = true;
                subscription?.remove();
            }
        };
    }

    /** @param {(() => void)=} callback */
    wait(callback) {
        return this.ready.then(() => this.target.wait(callback));
    }

    close() {
        this.ready.then(() => this.target.close());
    }
}

/**
 * @param {cockpit.JsonObject} options
 * @returns {cockpit.DBusClient} (on macOS, only the parts that the Services page uses)
 */
export function systemd1_client(options) {
    return /** @type {cockpit.DBusClient} */ (/** @type {unknown} */ (new Systemd1Client(options)));
}
