/*
 * Copyright (C) 2026 Jiaxing Hu
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

/* The application firewall of macOS, for the firewall page.
 *
 * It has no zones, services or ports: it allows or blocks incoming
 * connections per application, with a few global settings.  socketfilterfw(8)
 * reads all of that without root; changing it needs root.
 */

import cockpit from 'cockpit';
import { superuser } from 'superuser';

const SOCKETFILTERFW = "/usr/libexec/ApplicationFirewall/socketfilterfw";

export interface MacOSApp {
    path: string;
    allowed: boolean;
}

export interface MacOSFirewallState {
    enabled: boolean;
    blockAll: boolean;
    stealth: boolean;
    allowSigned: boolean;
    allowSignedDownloaded: boolean;
    apps: MacOSApp[];
}

/* The parts of firewall-client.js that the macOS firewall sets */
export interface MacOSFirewall {
    macos?: MacOSFirewallState;
    enabled: boolean;
    ready: boolean;
    installed: boolean;
    readonly: boolean;
    debouncedEvent: (event: string) => void;
    dispatchEvent: (event: string) => void;
    enable: () => Promise<unknown>;
    disable: () => Promise<unknown>;
    setBlockAll: (on: boolean) => Promise<unknown>;
    setStealth: (on: boolean) => Promise<unknown>;
    setAllowSigned: (on: boolean) => Promise<unknown>;
    setAllowSignedDownloaded: (on: boolean) => Promise<unknown>;
    allowApp: (path: string) => Promise<unknown>;
    blockApp: (path: string) => Promise<unknown>;
    removeApp: (path: string) => Promise<unknown>;
}

/* "Firewall is enabled. (State = 1)", "Firewall stealth mode is off", ... */
export function parse_settings(text: string): Omit<MacOSFirewallState, "apps"> {
    const on = (re: RegExp) => re.test(text);
    return {
        enabled: on(/Firewall is enabled/),
        blockAll: on(/block all state set to enabled/),
        stealth: on(/stealth mode is on/),
        allowSigned: on(/allow built-in signed software ENABLED/),
        allowSignedDownloaded: on(/allow downloaded signed software ENABLED/),
    };
}

/*  1 : /usr/libexec/remoted
 *              (Allow incoming connections)
 */
export function parse_apps(text: string): MacOSApp[] {
    const apps: MacOSApp[] = [];
    for (const match of text.matchAll(/^\s*\d+ : (.+?)\s*\n\s*\((Allow|Block) incoming connections\)/gm))
        apps.push({ path: match[1], allowed: match[2] === "Allow" });
    return apps;
}

export function init_macos(firewall: MacOSFirewall) {
    const run = (args: string[], superuser?: cockpit.SuperuserMode) =>
        cockpit.spawn([SOCKETFILTERFW, ...args], { err: "message", superuser });
    const change = (args: string[]) => run(args, "require").finally(refresh);
    const on_off = (on: boolean) => on ? "on" : "off";

    async function refresh() {
        const [settings, apps] = await Promise.all([
            run(["--getglobalstate", "--getblockall", "--getstealthmode", "--getallowsigned"]),
            run(["--listapps"]),
        ]);
        firewall.macos = { ...parse_settings(settings), apps: parse_apps(apps) };
        firewall.enabled = firewall.macos.enabled;
        firewall.ready = true;
        firewall.debouncedEvent('changed');
    }

    firewall.enable = () => change(["--setglobalstate", "on"]);
    firewall.disable = () => change(["--setglobalstate", "off"]);
    firewall.setBlockAll = on => change(["--setblockall", on_off(on)]);
    firewall.setStealth = on => change(["--setstealthmode", on_off(on)]);
    firewall.setAllowSigned = on => change(["--setallowsigned", on_off(on)]);
    firewall.setAllowSignedDownloaded = on => change(["--setallowsignedapp", on_off(on)]);
    firewall.allowApp = path => change(["--unblockapp", path]);
    firewall.blockApp = path => change(["--blockapp", path]);
    firewall.removeApp = path => change(["--remove", path]);

    const update_permission = () => {
        firewall.readonly = !superuser.allowed;
        firewall.debouncedEvent('changed');
    };
    superuser.addEventListener("changed", update_permission);
    update_permission();

    // System Settings can change it too
    document.addEventListener("visibilitychange", () => {
        if (!document.hidden)
            refresh().catch(ex => console.warn("socketfilterfw failed:", String(ex)));
    });

    refresh().catch(ex => {
        console.warn("socketfilterfw failed:", String(ex));
        firewall.installed = false;
        firewall.dispatchEvent('changed');
    });
}
