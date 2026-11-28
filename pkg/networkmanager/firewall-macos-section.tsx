/*
 * Copyright (C) 2026 Jiaxing Hu
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

/* The firewall page on macOS: instead of zones, the settings and the
 * applications of the application firewall, see firewall-macos.ts */

import cockpit from "cockpit";
import React from 'react';
import { Card, CardBody, CardHeader, CardTitle } from '@patternfly/react-core/dist/esm/components/Card/index.js';
import { DropdownItem } from '@patternfly/react-core/dist/esm/components/Dropdown/index.js';
import { Stack } from "@patternfly/react-core/dist/esm/layouts/Stack/index.js";
import { Switch } from "@patternfly/react-core/dist/esm/components/Switch/index.js";

import { ListingTable } from 'cockpit-components-table.jsx';
import { KebabDropdown } from "cockpit-components-dropdown";

import type { MacOSApp, MacOSFirewall } from './firewall-macos';

const _ = cockpit.gettext;

const SettingSwitch = ({ id, label, description, isChecked, isDisabled, onChange } : {
    id: string,
    label: string,
    description?: string,
    isChecked: boolean,
    isDisabled: boolean,
    onChange: (on: boolean) => Promise<unknown>,
}) => (
    <Switch id={id} label={label} isChecked={isChecked} isDisabled={isDisabled}
        {...description ? { description } : {}}
            onChange={(_event, value) => { onChange(value).catch(ex => console.warn(id, String(ex))) }} />
);

export const MacOSFirewallSection = ({ firewall } : { firewall: MacOSFirewall }) => {
    const { macos, readonly, enabled } = firewall;
    if (!macos)
        return null;

    // like System Settings: the options only apply while the firewall is on
    const disabled = readonly || !enabled;

    const appRow = (app: MacOSApp) => {
        const name = app.path.replace(/\/$/, "").split("/").pop() || app.path;
        const actions = !readonly && (
            <KebabDropdown toggleButtonId={"app-actions-" + name}
                           dropdownItems={[
                               app.allowed
                                   ? <DropdownItem key="block" onClick={() => firewall.blockApp(app.path)}>
                                       {_("Block incoming connections")}
                                   </DropdownItem>
                                   : <DropdownItem key="allow" onClick={() => firewall.allowApp(app.path)}>
                                       {_("Allow incoming connections")}
                                   </DropdownItem>,
                               <DropdownItem key="remove" className="pf-m-danger" onClick={() => firewall.removeApp(app.path)}>
                                   {_("Remove")}
                               </DropdownItem>,
                           ]} />
        );
        return {
            props: { key: app.path, "data-row-id": app.path },
            columns: [
                { title: <><strong>{name}</strong><div className="font-xs">{app.path}</div></> },
                { title: app.allowed ? _("Allowed") : _("Blocked") },
                { title: actions || null, props: { className: "pf-v6-c-table__action" } },
            ],
        };
    };

    return (
        <Stack hasGutter>
            <Card isPlain className="zone-section" id="firewall-macos-settings">
                <CardHeader className="zone-section-heading">
                    <CardTitle component="h2">{_("Settings")}</CardTitle>
                </CardHeader>
                <CardBody>
                    <Stack hasGutter>
                        <SettingSwitch id="firewall-block-all" label={_("Block all incoming connections")}
                                       description={_("Except those for basic internet services, such as DHCP and Bonjour")}
                                       isChecked={macos.blockAll} isDisabled={disabled} onChange={firewall.setBlockAll} />
                        <SettingSwitch id="firewall-allow-signed"
                                       label={_("Allow built-in software to receive incoming connections")}
                                       isChecked={macos.allowSigned} isDisabled={disabled} onChange={firewall.setAllowSigned} />
                        <SettingSwitch id="firewall-allow-signed-downloaded"
                                       label={_("Allow downloaded signed software to receive incoming connections")}
                                       isChecked={macos.allowSignedDownloaded} isDisabled={disabled}
                                       onChange={firewall.setAllowSignedDownloaded} />
                        <SettingSwitch id="firewall-stealth" label={_("Stealth mode")}
                                       description={_("Don't respond to probes, such as ping")}
                                       isChecked={macos.stealth} isDisabled={disabled} onChange={firewall.setStealth} />
                    </Stack>
                </CardBody>
            </Card>
            <Card isPlain className="zone-section" id="firewall-macos-apps">
                <CardHeader className="zone-section-heading">
                    <CardTitle component="h2">{_("Applications")}</CardTitle>
                </CardHeader>
                <CardBody className="contains-list">
                    <ListingTable columns={[
                        { title: _("Application"), props: { width: 60 } },
                        { title: _("Incoming connections"), props: { width: 30 } },
                        { title: "", props: { width: 10, screenReaderText: _("Actions") } },
                    ]}
                                  aria-label={_("Applications")}
                                  variant="compact"
                                  emptyCaption={_("No applications have been allowed or blocked")}
                                  rows={macos.apps.map(appRow)} />
                </CardBody>
            </Card>
        </Stack>
    );
};
