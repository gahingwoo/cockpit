/*
 * Copyright (C) 2026 Jiaxing Hu
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

/* The security features which a Mac should have on: System Integrity
 * Protection, FileVault and the application firewall.  Only shown on macOS;
 * reading them doesn't need admin access. */

import React, { useEffect, useState } from 'react';
import { Button } from "@patternfly/react-core/dist/esm/components/Button/index.js";
import { Flex, FlexItem } from "@patternfly/react-core/dist/esm/layouts/Flex/index.js";
import { CheckCircleIcon, ExclamationTriangleIcon } from '@patternfly/react-icons';

import cockpit from "cockpit";
import { is_macos } from "machine-info.js";

const _ = cockpit.gettext;

type Status = boolean | null; // null: unknown

async function status_of(argv: string[], on: RegExp, off: RegExp): Promise<Status> {
    try {
        const out = await cockpit.spawn(argv, { err: "ignore" });
        return on.test(out) ? true : off.test(out) ? false : null;
    } catch {
        return null;
    }
}

interface SecurityStatus {
    sip: Status;
    filevault: Status;
    firewall: Status;
}

async function get_security_status(): Promise<SecurityStatus> {
    const [sip, filevault, firewall] = await Promise.all([
        status_of(["csrutil", "status"], /status: enabled/, /status: disabled/),
        status_of(["fdesetup", "status"], /FileVault is On/, /FileVault is Off/),
        status_of(["/usr/libexec/ApplicationFirewall/socketfilterfw", "--getglobalstate"],
                  /is enabled|State = [12]/, /is disabled|State = 0/),
    ]);
    return { sip, filevault, firewall };
}

const StatusItem = ({ id, on, on_text, off_text, page } : {
    id: string, on: Status, on_text: string, off_text: string, page?: string,
}) => {
    if (on === null)
        return null;

    return (
        <li id={id}>
            <Flex flexWrap={{ default: 'nowrap' }} spaceItems={{ default: 'spaceItemsSm' }}>
                <FlexItem>
                    {on
                        ? <CheckCircleIcon className="ct-check-circle" />
                        : <ExclamationTriangleIcon className="ct-exclamation-triangle" />}
                </FlexItem>
                <FlexItem>
                    {page
                        ? <Button isInline variant="link" component="a"
                                  onClick={ev => { ev.preventDefault(); cockpit.jump(page) }}>
                            {on ? on_text : off_text}
                        </Button>
                        : (on ? on_text : off_text)}
                </FlexItem>
            </Flex>
        </li>
    );
};

export const MacSecurityStatus = () => {
    const [status, setStatus] = useState<SecurityStatus | null>(null);

    useEffect(() => {
        is_macos().then(macos => macos ? get_security_status() : null)
                .then(setStatus)
                .catch(ex => console.warn("Cannot get the macOS security status:", ex));
    }, []);

    if (!status)
        return null;

    return (
        <>
            <StatusItem id="system-health-sip" on={status.sip}
                        on_text={_("System Integrity Protection is on")}
                        off_text={_("System Integrity Protection is off")} />
            <StatusItem id="system-health-filevault" on={status.filevault}
                        on_text={_("FileVault disk encryption is on")}
                        off_text={_("FileVault disk encryption is off")} />
            <StatusItem id="system-health-firewall" on={status.firewall} page="/network/firewall"
                        on_text={_("Firewall is on")}
                        off_text={_("Firewall is off")} />
        </>
    );
};
