/*
 * Copyright (C) 2026 Jiaxing Hu
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

/* A D-Bus client for org.freedesktop.NetworkManager.
 *
 * On Linux this is the client of NetworkManager.  macOS has no
 * NetworkManager, so there this returns an object with the parts of the
 * cockpit.dbus() client API that the NetworkManager model uses, backed by
 * ifconfig(8) and networksetup(8), see macos-network.py:
 *
 *   network interface   →  Device, with its IP4Config and IP6Config
 *   network service     →  Settings.Connection, active while it is enabled
 *                           and its interface has addresses
 *
 * Interfaces without a network service, like utun0 or awdl0, are unmanaged.
 * Changing a connection runs networksetup as root.
 */

import cockpit from "cockpit";
import * as python from "python.js";
import { is_macos } from "machine-info.js";
import macos_network_py from "./macos-network.py";

const _ = cockpit.gettext;

const NM = "/org/freedesktop/NetworkManager";
const I_NM = "org.freedesktop.NetworkManager";
const I_PROPS = "org.freedesktop.DBus.Properties";
const I_SETTINGS = "org.freedesktop.NetworkManager.Settings";
const I_CONNECTION = "org.freedesktop.NetworkManager.Settings.Connection";
const I_DEVICE = "org.freedesktop.NetworkManager.Device";
const I_WIRELESS = "org.freedesktop.NetworkManager.Device.Wireless";
const I_ACTIVE = "org.freedesktop.NetworkManager.Connection.Active";
const I_IP4 = "org.freedesktop.NetworkManager.IP4Config";
const I_IP6 = "org.freedesktop.NetworkManager.IP6Config";

// NetworkManager's numbers
const DEVICE_STATE = { UNMANAGED: 10, UNAVAILABLE: 20, DISCONNECTED: 30, ACTIVATED: 100 };
const DEVICE_TYPE = { ETHERNET: 1, WIFI: 2, BRIDGE: 13, GENERIC: 14, TUN: 16, LOOPBACK: 32 };
const ACTIVATED = 2;

// look again this often while the page is shown
const REFRESH_INTERVAL = 30000;

/**
 * @typedef {{ address: string, prefix: number }} Address
 * @typedef {{ name: string, flags: string[], mtu: number, mac: string, ipv4: Address[], ipv6: Address[],
 *             active: boolean | null, speed: number, members: string[], port: string }} NetInterface
 * @typedef {{ method: string, address: string, prefix: number, gateway: string }} IPConfig
 * @typedef {{ name: string, port: string, device: string, enabled: boolean, order: number,
 *             ipv4: IPConfig, ipv6: IPConfig, dns: string[], search: string[], mtu: number }} Service
 * @typedef {(path: string, iface: string, member: string, args: any[]) => void} SignalCallback
 */

const variant = (/** @type {string} */ t, /** @type {any} */ v) => ({ t, v });

/** @param {string} name @param {string} message */
function dbus_error(name, message) {
    return Object.assign(new Error(message), { name, problem: null });
}

/** @param {NetInterface} iface */
function device_type(iface) {
    const name = iface.name;
    if (name.startsWith("lo"))
        return DEVICE_TYPE.LOOPBACK;
    if (iface.port === "Wi-Fi")
        return DEVICE_TYPE.WIFI;
    if (name.startsWith("bridge"))
        return DEVICE_TYPE.BRIDGE;
    if (/^(utun|ipsec|ppp)/.test(name))
        return DEVICE_TYPE.TUN;
    if (name.startsWith("en") && iface.port)
        return DEVICE_TYPE.ETHERNET;
    return DEVICE_TYPE.GENERIC;
}

/** @param {number} type */
function connection_type(type) {
    return type === DEVICE_TYPE.WIFI ? "802-11-wireless" : type === DEVICE_TYPE.BRIDGE ? "bridge" : "802-3-ethernet";
}

/** A stable UUID for a network service, from its name
 * @param {string} name */
function service_uuid(name) {
    let h1 = 0x811c9dc5;
    let h2 = 0x01000193;
    for (const c of name) {
        h1 = Math.imul(h1 ^ c.charCodeAt(0), 16777619) >>> 0;
        h2 = Math.imul(h2 + c.charCodeAt(0), 2246822519) >>> 0;
    }
    const hex = (h1.toString(16).padStart(8, "0") + h2.toString(16).padStart(8, "0")).repeat(2);
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-4${hex.slice(13, 16)}-8${hex.slice(17, 20)}-${hex.slice(20, 32)}`;
}

/** @param {Address[]} addresses */
function address_data(addresses) {
    return addresses.map(a => ({ address: variant("s", a.address), prefix: variant("u", a.prefix) }));
}

/** @param {number} prefix */
function prefix_to_mask(prefix) {
    const bits = prefix ? (0xffffffff << (32 - prefix)) >>> 0 : 0;
    return [24, 16, 8, 0].map(shift => (bits >>> shift) & 0xff).join(".");
}

class MacNMClient {
    constructor() {
        cockpit.event_target(this);
        /** @type {{ match: any, callback: SignalCallback }[]} */
        this.subscriptions = [];
        /** @type {Record<string, Record<string, Record<string, any>>>} the objects, as notify data */
        this.objects = {};
        /** @type {Record<string, Service>} connection path → service */
        this.services = {};
        /** @type {Record<string, any>} connection path → settings, as GetSettings returns them */
        this.settings = {};
        /** @type {Record<string, string>} interface name → device path, kept across refreshes */
        this.device_paths = {};
        /** @type {Record<string, string>} service name → connection path */
        this.connection_paths = {};
        this.watching = false;
        this.timer = null;
        this.ready = this.refresh();
        this.ready.then(() => /** @type {any} */ (this).dispatchEvent("owner", ":1.macos"));

        this.onVisibility = () => {
            if (!cockpit.hidden)
                this.refresh().catch(ex => console.warn("macos-network.py failed:", ex.toString()));
        };
        cockpit.addEventListener("visibilitychange", this.onVisibility);
        this.timer = window.setInterval(this.onVisibility, REFRESH_INTERVAL);
    }

    /** @param {Record<string, string>} paths @param {string} key @param {string} kind */
    path_for(paths, key, kind) {
        if (!paths[key])
            paths[key] = `${NM}/${kind}/${Object.keys(paths).length + 1}`;
        return paths[key];
    }

    async refresh() {
        /** @type {{ interfaces: NetInterface[], services: Service[] }} */
        const data = JSON.parse(await python.spawn(macos_network_py, [], { err: "message" }));
        /** @type {Record<string, Record<string, Record<string, any>>>} */
        const objects = {};
        /** @type {Record<string, Service>} */
        const services = {};
        /** @type {Record<string, any>} */
        const settings = {};
        const devices = [];
        const active_connections = [];
        const connections = [];

        const service_for = (/** @type {string} */ name) => data.services.find(s => s.device === name);

        for (const service of data.services) {
            const path = this.path_for(this.connection_paths, service.name, "Settings");
            const iface = data.interfaces.find(i => i.name === service.device);
            services[path] = service;
            settings[path] = this.service_settings(service, iface);
            connections.push(path);
            objects[path] = { [I_CONNECTION]: { Unsaved: false } };
        }

        for (const iface of data.interfaces) {
            const path = this.path_for(this.device_paths, iface.name, "Devices");
            const number = path.split("/").pop();
            const type = device_type(iface);
            const service = service_for(iface.name);
            const connection = service ? this.connection_paths[service.name] : null;
            const carrier = iface.active !== false;
            const has_addresses = iface.ipv4.length > 0 || iface.ipv6.some(a => !a.address.startsWith("fe80:"));

            let state = DEVICE_STATE.UNMANAGED;
            if (service && type !== DEVICE_TYPE.LOOPBACK) {
                if (!service.enabled)
                    state = DEVICE_STATE.DISCONNECTED;
                else if (!carrier)
                    state = DEVICE_STATE.UNAVAILABLE;
                else
                    state = has_addresses ? DEVICE_STATE.ACTIVATED : DEVICE_STATE.DISCONNECTED;
            }

            const ip4 = `${NM}/IP4Config/${number}`;
            const ip6 = `${NM}/IP6Config/${number}`;
            objects[ip4] = { [I_IP4]: { AddressData: address_data(iface.ipv4) } };
            objects[ip6] = { [I_IP6]: { AddressData: address_data(iface.ipv6) } };

            let active = "/";
            if (state === DEVICE_STATE.ACTIVATED && connection) {
                active = `${NM}/ActiveConnection/${number}`;
                objects[active] = {
                    [I_ACTIVE]: { Connection: connection, Ip4Config: ip4, Ip6Config: ip6, State: ACTIVATED, Group: "/" }
                };
                active_connections.push(active);
            }

            objects[path] = {
                [I_DEVICE]: {
                    DeviceType: type,
                    Interface: iface.name,
                    State: state,
                    StateReason: [state, 0],
                    HwAddress: iface.mac,
                    AvailableConnections: connection ? [connection] : [],
                    ActiveConnection: active,
                    Ip4Config: ip4,
                    Ip6Config: ip6,
                    Udi: "",
                    IdVendor: "",
                    IdModel: iface.port,
                    Driver: "",
                    Carrier: carrier,
                    Speed: iface.speed,
                    Managed: state !== DEVICE_STATE.UNMANAGED,
                },
            };
            if (type === DEVICE_TYPE.WIFI) {
                // macOS only tells the name of the network to apps with location access
                objects[path][I_WIRELESS] = { AccessPoints: [], ActiveAccessPoint: "/" };
            }
            devices.push(path);
        }

        objects[NM] = { [I_NM]: { Version: "1.52.0", Capabilities: [], Devices: devices, ActiveConnections: active_connections } };
        objects[`${NM}/Settings`] = { [I_SETTINGS]: { Connections: connections } };

        const old = this.objects;
        this.objects = objects;
        this.services = services;
        this.settings = settings;

        if (this.watching) {
            /** @type {Record<string, any>} */
            const changes = { ...objects };
            for (const path in old) {
                if (!objects[path])
                    changes[path] = Object.fromEntries(Object.keys(old[path]).map(iface => [iface, null]));
            }
            /** @type {any} */ (this).dispatchEvent("notify", changes);
            for (const path of connections)
                this.emit(path, I_CONNECTION, "Updated", []);
        }
    }

    /** NetworkManager's settings of a network service, as variants
     * @param {Service} service @param {NetInterface | undefined} iface */
    service_settings(service, iface) {
        const type = connection_type(iface ? device_type(iface) : DEVICE_TYPE.ETHERNET);
        const ipv4 = service.ipv4;
        const ipv6 = service.ipv6;
        /** @type {Record<string, Record<string, any>>} */
        const settings = {
            connection: {
                id: variant("s", service.name),
                uuid: variant("s", service_uuid(service.name)),
                type: variant("s", type),
                "interface-name": variant("s", service.device),
                autoconnect: variant("b", service.enabled),
                // the service order: earlier services are preferred
                "autoconnect-priority": variant("i", -service.order),
            },
            ipv4: {
                method: variant("s", ipv4.method),
                "address-data": variant("aa{sv}", ipv4.method === "manual" && ipv4.address
                    ? address_data([{ address: ipv4.address, prefix: ipv4.prefix }])
                    : []),
                gateway: variant("s", ipv4.method === "manual" ? ipv4.gateway : ""),
                "dns-data": variant("as", service.dns),
                "dns-search": variant("as", service.search),
                // DNS servers of a service replace the ones from DHCP
                "ignore-auto-dns": variant("b", service.dns.length > 0),
            },
            ipv6: {
                method: variant("s", ipv6.method),
                "address-data": variant("aa{sv}", ipv6.method === "manual" && ipv6.address
                    ? address_data([{ address: ipv6.address, prefix: ipv6.prefix }])
                    : []),
                gateway: variant("s", ipv6.method === "manual" ? ipv6.gateway : ""),
                "dns-data": variant("as", []),
                "dns-search": variant("as", []),
            },
        };
        if (type === "802-3-ethernet")
            settings["802-3-ethernet"] = { mtu: variant("u", service.mtu) };
        if (type === "bridge")
            settings.bridge = { "interface-name": variant("s", service.device) };
        return settings;
    }

    /** @param {string} path @param {string} iface @param {string} member @param {any[]} args */
    emit(path, iface, member, args) {
        for (const { match, callback } of this.subscriptions) {
            if ((!match.path || match.path === path) && (!match.interface || match.interface === iface) &&
                (!match.member || match.member === member))
                callback(path, iface, member, args);
        }
    }

    /** @param {string[]} args */
    networksetup(args) {
        return cockpit.spawn(["networksetup", ...args], { superuser: "require", err: "message" });
    }

    /** Apply new settings to a network service with networksetup.  Only
     * changes what changed: networksetup -setdhcp renews the lease, for example.
     * @param {string} path @param {Record<string, Record<string, any>>} settings */
    async update(path, settings) {
        const service = this.services[path];
        if (!service)
            throw dbus_error("org.freedesktop.NetworkManager.Settings.InvalidConnection", "No such connection");
        const old = this.settings[path];
        const get = (/** @type {Record<string, any>} */ s, /** @type {string} */ a, /** @type {string} */ b, /** @type {any} */ def) =>
            s[a]?.[b]?.v ?? def;
        const same = (/** @type {string} */ a, /** @type {string} */ b) =>
            JSON.stringify(get(settings, a, b, null)) === JSON.stringify(get(old, a, b, null));
        const name = service.name;
        const commands = [];

        if (!same("ipv4", "method") || !same("ipv4", "address-data") || !same("ipv4", "gateway")) {
            const method = get(settings, "ipv4", "method", "auto");
            if (method === "auto") {
                commands.push(["-setdhcp", name]);
            } else if (method === "manual") {
                const address = get(settings, "ipv4", "address-data", [])[0];
                if (!address)
                    throw new Error(_("A manual IPv4 configuration needs an address"));
                commands.push(["-setmanual", name, address.address.v, prefix_to_mask(address.prefix.v),
                    get(settings, "ipv4", "gateway", "")]);
            } else {
                commands.push(["-setv4off", name]);
            }
        }

        if (!same("ipv6", "method") || !same("ipv6", "address-data") || !same("ipv6", "gateway")) {
            const method = get(settings, "ipv6", "method", "auto");
            if (method === "manual") {
                const address = get(settings, "ipv6", "address-data", [])[0];
                if (!address)
                    throw new Error(_("A manual IPv6 configuration needs an address"));
                commands.push(["-setv6manual", name, address.address.v, String(address.prefix.v),
                    get(settings, "ipv6", "gateway", "")]);
            } else if (method === "link-local") {
                commands.push(["-setv6LinkLocal", name]);
            } else if (method === "ignore" || method === "disabled") {
                commands.push(["-setv6off", name]);
            } else {
                commands.push(["-setv6automatic", name]);
            }
        }

        // macOS has one list of DNS servers and search domains per service
        const dns = [...get(settings, "ipv4", "dns-data", []), ...get(settings, "ipv6", "dns-data", [])];
        if (JSON.stringify(dns) !== JSON.stringify(service.dns))
            commands.push(["-setdnsservers", name, ...(dns.length ? dns : ["Empty"])]);
        const search = [...get(settings, "ipv4", "dns-search", []), ...get(settings, "ipv6", "dns-search", [])];
        if (JSON.stringify(search) !== JSON.stringify(service.search))
            commands.push(["-setsearchdomains", name, ...(search.length ? search : ["Empty"])]);

        const mtu = get(settings, "802-3-ethernet", "mtu", 0);
        if (mtu && mtu !== service.mtu)
            commands.push(["-setMTU", service.device, String(mtu)]);

        const autoconnect = get(settings, "connection", "autoconnect", true);
        if (autoconnect !== service.enabled)
            commands.push(["-setnetworkserviceenabled", name, autoconnect ? "on" : "off"]);

        for (const command of commands)
            await this.networksetup(command);
        await this.refresh();
    }

    /** @param {string} connection @param {boolean} on */
    async set_enabled(connection, on) {
        const service = this.services[connection];
        if (!service)
            throw dbus_error("org.freedesktop.NetworkManager.UnknownConnection", "No such connection");
        await this.networksetup(["-setnetworkserviceenabled", service.name, on ? "on" : "off"]);
        await this.refresh();
    }

    /** @param {string} path @param {string} iface @param {string} method @param {any[]} args */
    async handle(path, iface, method, args) {
        await this.ready;
        if (iface === I_PROPS && (method === "Get" || method === "GetAll")) {
            const props = this.objects[path]?.[args[0]];
            if (!props)
                throw dbus_error("org.freedesktop.DBus.Error.UnknownObject", `No object ${path}`);
            if (method === "GetAll")
                return [Object.fromEntries(Object.entries(props).map(([k, v]) => [k, variant("v", v)]))];
            if (!(args[1] in props))
                throw dbus_error("org.freedesktop.DBus.Error.UnknownProperty", `No property ${args[1]}`);
            return [variant("s", props[args[1]])];
        }

        if (iface === I_CONNECTION) {
            if (method === "GetSettings") {
                if (!this.settings[path])
                    throw dbus_error("org.freedesktop.NetworkManager.Settings.InvalidConnection", "No such connection");
                return [this.settings[path]];
            }
            if (method === "Update") {
                await this.update(path, args[0]);
                return [];
            }
        }

        if (iface === I_NM && method === "ActivateConnection") {
            await this.set_enabled(args[0], true);
            return ["/"];
        }
        if (iface === I_NM && method === "DeactivateConnection") {
            const active = this.objects[args[0]]?.[I_ACTIVE];
            if (active)
                await this.set_enabled(active.Connection, false);
            return [];
        }
        if (iface === I_DEVICE && method === "Disconnect") {
            const connection = this.objects[path]?.[I_DEVICE]?.AvailableConnections?.[0];
            if (connection)
                await this.set_enabled(connection, false);
            return [];
        }

        // Checkpoints, new and deleted connections, Wi-Fi scans: not on macOS
        throw dbus_error("org.freedesktop.DBus.Error.UnknownMethod", `${iface}.${method} is not supported on macOS`);
    }

    /** Like cockpit.dbus(): the promise also passes the options of the reply
     * @param {string} path @param {string} iface @param {string} method @param {any[]} args */
    call(path, iface, method, args) {
        const dfd = /** @type {any} */ (cockpit.defer()); // resolves with the options of the reply too
        this.handle(path, iface, method, args || [])
                .then(reply => dfd.resolve(reply, { flags: "<" }))
                .catch(ex => dfd.reject(ex));
        return dfd.promise;
    }

    /** @param {any} match @param {SignalCallback} callback */
    subscribe(match, callback) {
        const subscription = { match, callback };
        this.subscriptions.push(subscription);
        return { remove: () => { this.subscriptions = this.subscriptions.filter(s => s !== subscription) } };
    }

    /** @param {any} _match */
    watch(_match) {
        this.watching = true;
        this.ready.then(() => /** @type {any} */ (this).dispatchEvent("notify", this.objects));
        return { remove: () => { this.watching = false } };
    }

    /** @param {(() => void)=} callback */
    wait(callback) {
        return this.ready.then(() => { if (callback) callback(); });
    }

    close() {
        this.subscriptions = [];
        this.watching = false;
        if (this.timer)
            window.clearInterval(this.timer);
        cockpit.removeEventListener("visibilitychange", this.onVisibility);
    }
}

/* Forwards to the client for this machine once it knows which one that is */
class NMClient {
    /** @param {cockpit.JsonObject} options */
    constructor(options) {
        cockpit.event_target(this);
        /** @type {any} */
        this.target = null;
        this.ready = is_macos().then(macos => {
            this.target = macos ? new MacNMClient() : cockpit.dbus(I_NM, options);
            for (const event of ["notify", "owner", "meta"])
                this.target.addEventListener(event, (/** @type {any} */ ev, /** @type {any} */ data) =>
                    /** @type {any} */ (this).dispatchEvent(event, data));
        });
    }

    /** @param {string} path @param {string} iface @param {string} method @param {any} args @param {any=} options */
    call(path, iface, method, args, options) {
        // not through a promise chain, which would lose the options of the reply
        const dfd = /** @type {any} */ (cockpit.defer()); // resolves with the options of the reply too
        this.ready.then(() => {
            this.target.call(path, iface, method, args, options)
                    .then((/** @type {any} */ reply, /** @type {any} */ reply_options) => dfd.resolve(reply, reply_options),
                          (/** @type {any} */ ex) => dfd.reject(ex));
        }).catch(ex => dfd.reject(ex));
        return dfd.promise;
    }

    /** @param {any} match @param {SignalCallback} callback */
    subscribe(match, callback) {
        /** @type {{ remove: () => void } | null} */
        let subscription = null;
        let removed = false;
        this.ready.then(() => {
            if (!removed)
                subscription = this.target.subscribe(match, callback);
        });
        return { remove: () => { removed = true; subscription?.remove() } };
    }

    /** @param {any} match */
    watch(match) {
        /** @type {{ remove: () => void } | null} */
        let watch = null;
        let removed = false;
        this.ready.then(() => {
            if (!removed)
                watch = this.target.watch(match);
        });
        return { remove: () => { removed = true; watch?.remove() } };
    }

    /** @param {(() => void)=} callback */
    wait(callback) {
        return this.ready.then(() => this.target.wait(callback));
    }

    /** @param {any=} problem */
    close(problem) {
        this.ready.then(() => this.target.close(problem));
    }
}

/** Whether this is macOS, where network services can be changed, but
 *  interfaces like bonds, bridges or VPNs can't be created, deleted or
 *  configured here.  Valid once the model has loaded. */
export function on_macos() {
    return cockpit.info?.os_release?.ID === "macos";
}

/** The NetworkManager client, or on macOS one that works like it.
 *  OPTIONS are passed to cockpit.dbus().
 * @param {cockpit.JsonObject} [options]
 * @returns {cockpit.DBusClient}
 */
export function nm_client(options = {}) {
    return /** @type {cockpit.DBusClient} */ (/** @type {unknown} */ (new NMClient(options)));
}
