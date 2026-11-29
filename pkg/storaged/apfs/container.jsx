/*
 * Copyright (C) 2026 Jiaxing Hu
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

/* APFS on macOS: a partition holds a container, and the volumes in the
 * container share its space.  The bridge exports the volumes with an
 * org.freedesktop.UDisks2.APFS.Volume interface that names the partition of
 * their container; see udisks_macos.py.
 */

import cockpit from "cockpit";
import React from "react";

import { CardBody } from "@patternfly/react-core/dist/esm/components/Card/index.js";
import { DescriptionList } from "@patternfly/react-core/dist/esm/components/DescriptionList/index.js";

import client from "../client";
import { new_card, ChildrenTable, StorageCard, StorageDescription } from "../pages.jsx";
import { StorageUsageBar } from "../storage-controls.jsx";
import { decode_filename } from "../utils.js";

const _ = cockpit.gettext;

/* The volumes in the container of BLOCK, the ones that people use first */
function container_volumes(block) {
    return Object.values(client.apfs_volumes || {})
            .filter(volume => volume.Container === block.path && client.blocks[volume.path])
            .sort((a, b) => (a.OSInternal - b.OSInternal) || a.Name.localeCompare(b.Name));
}

export function make_apfs_container_card(next, block) {
    const used = container_volumes(block).reduce((sum, volume) => sum + volume.CapacityInUse, 0);
    return new_card({
        title: _("APFS container"),
        next,
        page_size: <StorageUsageBar stats={[used, block.Size]} short />,
        component: APFSContainerCard,
        props: { block },
    });
}

const APFSContainerCard = ({ card, block }) => {
    const volumes = container_volumes(block);
    // the volumes of a container share its space
    const used = volumes.reduce((sum, volume) => sum + volume.CapacityInUse, 0);

    return (
        <StorageCard card={card}>
            <CardBody>
                <DescriptionList className="pf-m-horizontal-on-sm">
                    <StorageDescription title={_("Usage")}>
                        <StorageUsageBar stats={[used, block.Size]} />
                    </StorageDescription>
                    <StorageDescription title={_("Volumes")} value={String(volumes.length)} />
                </DescriptionList>
            </CardBody>
            <ChildrenTable emptyCaption={_("No volumes")}
                           aria-label={_("APFS volumes")}
                           page={card.page} />
        </StorageCard>
    );
};

/* A page for each volume of the container of BLOCK, below PARENT */
export function make_apfs_volume_pages(parent, block, make_block_page) {
    for (const volume of container_volumes(block)) {
        const volume_block = client.blocks[volume.path];
        const fsys = client.blocks_fsys[volume.path];
        const mount_point = fsys?.MountPoints.length ? decode_filename(fsys.MountPoints[0]) : null;
        const card = new_card({
            title: _("APFS volume"),
            type_extra: volume.OSInternal ? _("system") : null,
            location: mount_point,
            page_location: ["apfs", decode_filename(volume_block.Device).replace(/^\/dev\//, "")],
            page_name: volume.Snapshot
                ? cockpit.format(_("$0 snapshot"), volume.Name)
                : (volume.Name || decode_filename(volume_block.Device)),
            page_size: <StorageUsageBar stats={[volume.CapacityInUse, block.Size]} short />,
            component: APFSVolumeCard,
            props: { volume, volume_block },
        });
        make_block_page(parent, volume_block, card);
    }
}

const APFSVolumeCard = ({ card, volume, volume_block }) => {
    return (
        <StorageCard card={card}>
            <CardBody>
                <DescriptionList className="pf-m-horizontal-on-sm">
                    <StorageDescription title={_("Name")} value={volume.Name || "-"} />
                    {volume.Snapshot &&
                        <StorageDescription title={_("Kind")} value={_("Sealed system snapshot, from which macOS starts")} />}
                    <StorageDescription title={_("Device")} value={decode_filename(volume_block.Device)} />
                    <StorageDescription title={_("Used")}
                                        value={cockpit.format_bytes(volume.CapacityInUse)} />
                    <StorageDescription title={_("UUID")} value={volume_block.IdUUID || "-"} />
                </DescriptionList>
            </CardBody>
        </StorageCard>
    );
};
