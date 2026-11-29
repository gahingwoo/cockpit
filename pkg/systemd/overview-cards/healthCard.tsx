/*
 * Copyright (C) 2019 Red Hat, Inc.
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

import React, { useEffect, useState } from 'react';
import { Card, CardBody, CardFooter, CardTitle } from "@patternfly/react-core/dist/esm/components/Card/index.js";

import cockpit from "cockpit";
import { PageStatusNotifications } from "../page-status.jsx";
import { InsightsStatus } from "./insights.jsx";
import { ShutDownStatus } from "./shutdownStatus.jsx";
import { UncleanShutdownStatus } from "./uncleanShutdownStatus.jsx";
import LastLogin from "./lastLogin.jsx";
import { CryptoPolicyStatus } from "./cryptoPolicies.jsx";

import "./healthCard.scss";
import { SmartOverviewStatus } from './smart-status.jsx';
import { MacSecurityStatus } from './macosStatus.jsx';
import { is_macos } from "machine-info.js";

const _ = cockpit.gettext;

export const HealthCard = () => {
    // Insights, logind and UDisks2 aren't there on macOS; null until known
    const [macos, setMacOS] = useState<boolean | null>(null);
    useEffect(() => { is_macos().then(setMacOS) }, []);

    return (
        <Card className="system-health">
            <CardTitle>{_("Health")}</CardTitle>
            <CardBody>
                <ul className="system-health-events">
                    <PageStatusNotifications />
                    {macos === false && <InsightsStatus />}
                    <CryptoPolicyStatus />
                    {macos === false && <ShutDownStatus />}
                    <UncleanShutdownStatus />
                    {macos === false && <SmartOverviewStatus />}
                    <MacSecurityStatus />
                    <LastLogin />
                </ul>
            </CardBody>
            <CardFooter />
        </Card>
    );
};
