/*
 * Copyright (C) 2018 Red Hat, Inc.
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

import cockpit from "cockpit";
const _ = cockpit.gettext;

// macOS has no /proc or /sys; the bridge reports it with ID=macos.
/** @type {Promise<boolean> | null} */
let macos_promise = null;
export function is_macos() {
    if (!macos_promise)
        macos_promise = cockpit.init().then(() => cockpit.info.os_release?.ID === "macos");
    return macos_promise;
}

/** @param {...string} names */
function sysctl(...names) {
    return cockpit.spawn(["sysctl", "-n", ...names], { err: "message" })
            .then(output => output.split("\n"));
}

async function macos_cpu_ram_info() {
    const [memsize, ncpu, brand, swapusage] = await sysctl("hw.memsize", "hw.ncpu",
                                                           "machdep.cpu.brand_string", "vm.swapusage");
    /** @type {{ memory: number, cpus: number, cpu_model: string, swap?: number }} */
    const info = { memory: Number(memsize), cpus: Number(ncpu), cpu_model: brand };
    // "total = 2048.00M  used = 1024.00M  free = 1024.00M  (encrypted)"
    const swap_match = swapusage.match(/total = ([0-9.]+)M/);
    if (swap_match)
        info.swap = Math.round(parseFloat(swap_match[1]) * 1024 * 1024);
    return info;
}

export const cpu_ram_info = async () => {
    if (await is_macos())
        return macos_cpu_ram_info();
    return linux_cpu_ram_info();
};

const linux_cpu_ram_info = () =>
    cockpit.spawn(["cat", "/proc/meminfo", "/proc/cpuinfo"])
            .then(text => {
                const info = { };
                const memtotal_match = text.match(/MemTotal:[^0-9]*([0-9]+) [kK]B/);
                const total_kb = memtotal_match && parseInt(memtotal_match[1], 10);
                if (total_kb)
                    info.memory = total_kb * 1024;

                const available_match = text.match(/MemAvailable:[^0-9]*([0-9]+) [kK]B/);
                const available_kb = available_match && parseInt(available_match[1], 10);
                if (available_kb)
                    info.available_memory = available_kb * 1024;

                const swap_match = text.match(/SwapTotal:[^0-9]*([0-9]+) [kK]B/);
                const swap_total_kb = swap_match && parseInt(swap_match[1], 10);
                if (swap_total_kb)
                    info.swap = swap_total_kb * 1024;

                let model_match = text.match(/^model name\s*:\s*(.*)$/m);
                if (!model_match)
                    model_match = text.match(/^cpu\s*:\s*(.*)$/m); // PowerPC
                if (!model_match)
                    model_match = text.match(/^vendor_id\s*:\s*(.*)$/m); // s390x
                if (!model_match)
                    model_match = text.match(/^Model Name\s*:\s*(.*)$/m); // LoongArch
                if (model_match)
                    info.cpu_model = model_match[1];

                info.cpus = 0;
                const re = /^(processor|cpu number)\s*:/gm;
                while (re.test(text))
                    info.cpus += 1;
                return info;
            });

// https://www.dmtf.org/sites/default/files/standards/documents/DSP0134_2.7.1.pdf
const chassis_types = [
    undefined,
    _("Other"),
    _("Unknown"),
    _("Desktop"),
    _("Low profile desktop"),
    _("Pizza box"),
    _("Mini tower"),
    _("Tower"),
    _("Portable"),
    _("Laptop"),
    _("Notebook"),
    _("Handheld"),
    _("Docking station"),
    _("All-in-one"),
    _("Sub-Notebook"),
    _("Space-saving computer"),
    _("Lunch box"), /* 0x10 */
    _("Main server chassis"),
    _("Expansion chassis"),
    _("Sub-Chassis"),
    _("Bus expansion chassis"),
    _("Peripheral chassis"),
    _("RAID chassis"),
    _("Rack mount chassis"),
    _("Sealed-case PC"),
    _("Multi-system chassis"),
    _("Compact PCI"), /* 0x1A */
    _("Advanced TCA"),
    _("Blade"),
    _("Blade enclosure"),
    _("Tablet"),
    _("Convertible"),
    _("Detachable"), /* 0x20 */
    _("IoT gateway"),
    _("Embedded PC"),
    _("Mini PC"),
    _("Stick PC"),
];

function parseDMIFields(text) {
    const info = {};
    text.split("\n").forEach(line => {
        const sep = line.indexOf(':');
        if (sep <= 0)
            return;
        const file = line.slice(0, sep);
        const key = file.slice(file.lastIndexOf('/') + 1);
        let value = line.slice(sep + 1);

        // clean up after lazy OEMs
        if (value.match(/to be filled by o\.?e\.?m\.?/i))
            value = "";

        info[key] = value;

        if (key === "chassis_type")
            info[key + "_str"] = chassis_types[parseInt(value)] || chassis_types[2]; // fall back to "Unknown"
    });
    return info;
}

// The same keys as dmi_info() on Linux, from system_profiler
async function macos_dmi_info() {
    const json = await cockpit.spawn(["system_profiler", "-json", "SPHardwareDataType"], { err: "message" });
    const hw = JSON.parse(json).SPHardwareDataType?.[0] || {};
    const model = hw.machine_name || "";
    const chassis = /book/i.test(model) ? 9 : 3; // laptop or desktop
    return {
        sys_vendor: "Apple Inc.",
        product_name: hw.machine_model ? `${model} (${hw.machine_model})` : model,
        product_version: hw.model_number || "",
        product_serial: hw.serial_number || "",
        bios_vendor: "Apple Inc.",
        bios_version: hw.boot_rom_version || "",
        chassis_type: String(chassis),
        chassis_type_str: chassis_types[chassis],
    };
}

export async function dmi_info() {
    if (await is_macos())
        return macos_dmi_info();
    return linux_dmi_info();
}

// The contents of /etc/machine-id, or the platform UUID on macOS
export async function machine_id() {
    if (await is_macos()) {
        const out = await cockpit.spawn(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], { err: "message" });
        const match = out.match(/"IOPlatformUUID" = "([^"]+)"/);
        return match ? match[1] : null;
    }
    return cockpit.file("/etc/machine-id").read();
}

// Seconds since boot
export async function uptime() {
    if (await is_macos()) {
        // "{ sec = 1732000000, usec = 123456 } Mon Nov 23 19:21:49 2026"
        const [boottime] = await sysctl("kern.boottime");
        const match = boottime.match(/sec = (\d+)/);
        if (!match)
            throw new Error("cannot parse kern.boottime: " + boottime);
        return Date.now() / 1000 - Number(match[1]);
    }
    const content = await cockpit.file("/proc/uptime").read();
    return parseFloat(content.split(' ')[0]);
}

// The 1, 5 and 15 minute load averages, as strings
export async function load_average() {
    if (await is_macos()) {
        // "{ 1.23 1.45 1.67 }"
        const [loadavg] = await sysctl("vm.loadavg");
        return loadavg.replace(/[{}]/g, "").trim().split(/\s+/)
                .slice(0, 3);
    }
    // format: three load averages, then process counters; e.g.: 0.67 1.00 0.78 2/725 87151
    const content = await cockpit.file("/proc/loadavg").read();
    if (content === null)
        throw new Error("/proc/loadavg does not exist");
    return content.split(' ').slice(0, 3);
}

function linux_dmi_info() {
    // the grep often/usually exits with 2, that's okay as long as we find *some* information
    return cockpit.script("grep -r . /sys/class/dmi/id || true", null,
                          { err: "message", superuser: "try" })
            .then((output) => parseDMIFields(output));
}

// decode a binary Uint8Array with a trailing null byte
function decode_proc_str(s) {
    return new TextDecoder().decode(s.slice(0, -1));
}

export function devicetree_info() {
    let model;
    let serial;

    return Promise.all([
        // these succeed with content === null if files are absent
        cockpit.file("/proc/device-tree/model", { binary: true }).read()
                .then(content => { model = content ? decode_proc_str(content) : null }),
        cockpit.file("/proc/device-tree/serial-number", { binary: true }).read()
                .then(content => { serial = content ? decode_proc_str(content) : null }),
    ])
            .then(() => ({ model, serial }));
}

/* we expect udev db paragraphs like this:
 *
   P: /devices/virtual/mem/null
   N: null
   E: DEVMODE=0666
   E: DEVNAME=/dev/null
   E: SUBSYSTEM=mem
*/

const udevPathRE = /^P: (.*)$/;
const udevPropertyRE = /^E: (\w+)=(.*)$/;

function parseUdevDB(text) {
    const info = {};
    text.split("\n\n").forEach(paragraph => {
        let syspath = null;
        const props = {};

        paragraph = paragraph.trim();
        if (!paragraph)
            return;

        paragraph.split("\n").forEach(line => {
            let match = line.match(udevPathRE);
            if (match) {
                syspath = match[1];
            } else {
                match = line.match(udevPropertyRE);
                if (match)
                    props[match[1]] = match[2];
            }
        });

        if (syspath)
            info[syspath] = props;
        else
            console.log("udev database paragraph is missing P:", paragraph);
    });
    return info;
}

// On macOS, describe the GPU and any PCI devices the way udev would
async function macos_udev_info() {
    const json = await cockpit.spawn(["system_profiler", "-json", "SPDisplaysDataType", "SPPCIDataType"],
                                     { err: "message" });
    const data = JSON.parse(json);
    /** @type {Record<string, Record<string, string>>} */
    const db = {};
    const vendor = (/** @type {string | undefined} */ v) => (v || "").replace(/^sppci_vendor_/, "");
    (data.SPDisplaysDataType || []).forEach((/** @type {any} */ gpu, /** @type {number} */ i) => {
        const cores = gpu.sppci_cores ? cockpit.format(_("$0 GPU cores"), gpu.sppci_cores) : "";
        db[`/macos/gpu${i}`] = {
            SUBSYSTEM: "pci",
            PCI_SLOT_NAME: gpu.sppci_bus === "spdisplays_builtin" ? _("Built-in") : (gpu.sppci_slot_name || ""),
            ID_PCI_CLASS_FROM_DATABASE: _("Display controller"),
            ID_VENDOR_FROM_DATABASE: vendor(gpu.spdisplays_vendor),
            ID_MODEL_FROM_DATABASE: [gpu.sppci_model || gpu._name, cores].filter(Boolean).join(", "),
        };
    });
    (data.SPPCIDataType || []).forEach((/** @type {any} */ dev, /** @type {number} */ i) => {
        db[`/macos/pci${i}`] = {
            SUBSYSTEM: "pci",
            PCI_SLOT_NAME: dev.sppci_slot_name || "",
            ID_PCI_CLASS_FROM_DATABASE: dev.sppci_device_type || "",
            ID_VENDOR_FROM_DATABASE: vendor(dev.sppci_vendor_id || dev["sppci_vendor-id"]),
            ID_MODEL_FROM_DATABASE: dev._name || dev.sppci_name || "",
        };
    });
    return db;
}

export async function udev_info() {
    if (await is_macos())
        return macos_udev_info();
    const output = await cockpit.spawn(["udevadm", "info", "--export-db"], { err: "message" });
    return parseUdevDB(output);
}

const memoryRE = /^([ \w]+): (.*)/;

// Process the dmidecode output and create a mapping of locator to DIMM properties
function parseMemoryInfo(text) {
    const info = {};
    text.split("\n\n").forEach(paragraph => {
        let locator = null;
        let bankLocator = null;
        const props = {};
        paragraph = paragraph.trim();
        if (!paragraph)
            return;

        paragraph.split("\n").forEach(line => {
            line = line.trim();
            const match = line.match(memoryRE);
            if (match)
                props[match[1]] = match[2];
        });

        locator = props.Locator;
        bankLocator = props['Bank Locator'];
        if (locator)
            info[bankLocator + locator] = props;
    });
    return processMemory(info);
}

// Select the useful properties to display
function processMemory(info) {
    const memoryArray = [];

    for (const dimm in info) {
        const memoryProperty = info[dimm];

        let memorySize = memoryProperty.Size || _("Unknown");
        if (memorySize.includes("MB")) {
            const memorySizeValue = parseInt(memorySize, 10);
            memorySize = cockpit.format(_("$0 GiB"), memorySizeValue / 1024);
        }

        let memoryTechnology = memoryProperty["Memory technology"];
        if (!memoryTechnology || memoryTechnology === "<OUT OF SPEC>")
            memoryTechnology = _("Unknown");

        let memoryRank = memoryProperty.Rank || _("Unknown");
        if (memoryRank === "1")
            memoryRank = _("Single rank");
        if (memoryRank === "2")
            memoryRank = _("Dual rank");

        memoryArray.push({
            locator: (memoryProperty['Bank Locator'] + ': ' + memoryProperty.Locator) || _("Unknown"),
            technology: memoryTechnology,
            type: memoryProperty.Type || _("Unknown"),
            size: memorySize,
            state: memoryProperty["Total Width"] === "Unknown" ? _("Absent") : _("Present"),
            rank: memoryRank,
            speed: memoryProperty.Speed || _("Unknown")
        });
    }

    return memoryArray;
}

// On macOS, Apple silicon reports one unified memory; Intel Macs a list of DIMMs
async function macos_memory_info() {
    const json = await cockpit.spawn(["system_profiler", "-json", "SPMemoryDataType"], { err: "message" });
    const items = JSON.parse(json).SPMemoryDataType || [];
    const unknown = _("Unknown");
    const dimms = items.flatMap((/** @type {any} */ item) => item._items || [item]);
    return dimms.map((/** @type {any} */ dimm) => ({
        locator: dimm._items ? dimm._name : (dimm._name || _("Built-in")),
        technology: dimm.dimm_manufacturer || unknown,
        type: dimm.dimm_type || unknown,
        size: (dimm.dimm_size || dimm.SPMemoryDataType || unknown).replace(/ GB$/, " GiB"),
        state: dimm.dimm_status === "empty" ? _("Absent") : _("Present"),
        rank: unknown,
        speed: dimm.dimm_speed || unknown,
    }));
}

export async function memory_info() {
    if (await is_macos())
        return macos_memory_info();
    const output = await cockpit.spawn(["dmidecode", "-t", "memory"],
                                       { environ: ["LC_ALL=C"], err: "message", superuser: "try" });
    return parseMemoryInfo(output);
}
