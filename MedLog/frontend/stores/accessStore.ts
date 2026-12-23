// The rights of the current user, as the server computes them (`GET /api/user/me/access`).
// Pages and components ask the getters below what the user may do; they never look at roles.
// Hiding a control is only a convenience: the server checks every request again.

import { defineStore } from '#imports'
import type {
    SchemaAccessCatalogRead,
    SchemaGrantScope,
    SchemaMyAccessRead,
    SchemaRoleRead,
} from "#open-fetch-schemas/medlogapi";

// The capability keys of the backend (`medlogserver/access/capabilities.py`). The API reports
// them as plain strings, so they are listed here once instead of being spelled out per getter.
type Capability =
    | 'study.view'
    | 'data.read'
    | 'data.write'
    | 'data.manage'
    | 'export.run'
    | 'study.configure'
    | 'study.open_access'
    | 'access.manage'
    | 'study.create'
    | 'user.read'
    | 'user.manage'
    | 'access.grant_global'
    | 'system.manage'
    | 'audit.read';

// A role together with the scope it would be granted in: the same role can be offered on one
// study and, separately, on all studies.
export interface GrantableRole {
    role: SchemaRoleRead,
    scope: SchemaGrantScope,
}

interface AccessStoreState {
    myAccess: SchemaMyAccessRead | null,
    catalog: SchemaAccessCatalogRead | null,
}

function hasStudyCapability(state: AccessStoreState, studyId: string | undefined, capability: Capability): boolean {
    if (!studyId) {
        return false;
    }

    // The capabilities of a study already include those of grants on all studies and of
    // instance roles, and leave out those a deactivated study blocks.
    const studyAccess = state.myAccess?.studies[studyId];
    return studyAccess?.capabilities.includes(capability) ?? false;
}

function hasInstanceCapability(state: AccessStoreState, capability: Capability): boolean {
    return state.myAccess?.instance.capabilities.includes(capability) ?? false;
}

function listRolesGrantableInScope(state: AccessStoreState, scope: SchemaGrantScope): GrantableRole[] {
    // `grantable_by_me` already applies the access management mode: in `idp` mode only
    // administrators may grant, as an emergency grant.
    return (state.catalog?.roles ?? [])
        .filter(role => role.allowed_scopes.includes(scope) && role.grantable_by_me[scope] === true)
        .map(role => ({ role: role, scope: scope }));
}

function hasCapabilityOnSomeStudy(state: AccessStoreState, capability: Capability): boolean {
    if (!state.myAccess) {
        return false;
    }

    return state.myAccess.all_studies.capabilities.includes(capability)
        || Object.values(state.myAccess.studies).some(studyAccess => studyAccess.capabilities.includes(capability));
}

export const useAccessStore = defineStore('AccessStore', {

    state: (): AccessStoreState => ({
        myAccess: null,
        catalog: null,
    }),
    actions: {
        async loadAccessOfCurrentUser() {
            this.myAccess = await useGetMyAccess();
            // Which roles the user may grant depends on their own rights, so the catalog is
            // loaded together with them.
            this.catalog = await useGetAccessCatalog();
        },
    },
    getters: {
        currentUserCanGrantGlobalRoles(state): boolean {
            return hasInstanceCapability(state, 'access.grant_global');
        },
        // In `idp` mode the identity provider manages rights: a grant in DZDMedLog is an emergency
        // grant and needs a reason and an end.
        isEmergencyGrantOnly(state): boolean {
            return state.myAccess?.mode === 'idp';
        },
        listGlobalRolesCurrentUserCanGrant(state): GrantableRole[] {
            return [
                ...listRolesGrantableInScope(state, 'instance'),
                ...listRolesGrantableInScope(state, 'all_studies'),
            ];
        },
        listStudyRolesCurrentUserCanGrant(state) {
            return (studyId?: string): GrantableRole[] => {
                // `grantable_by_me.study` means "on at least one study", so the study itself
                // is checked as well.
                if (!hasStudyCapability(state, studyId, 'access.manage')) {
                    return [];
                }

                return listRolesGrantableInScope(state, 'study');
            };
        },
        // The German label and description of a role, from the catalog of the server.
        getRoleFromCatalog(state) {
            return (roleKey: string): SchemaRoleRead | undefined => {
                return state.catalog?.roles.find(role => role.key === roleKey);
            };
        },
        currentUserCanCreateStudy(state): boolean {
            return hasInstanceCapability(state, 'study.create');
        },
        currentUserCanExport(state) {
            return (studyId?: string): boolean => hasStudyCapability(state, studyId, 'export.run');
        },
        currentUserCanInterview(state) {
            return (studyId?: string): boolean => {
                // The access snapshot is loaded once, a study may have been deactivated since.
                const studyStore = useStudyStore();
                if (!studyId || !studyStore.isStudyActive(studyId)) {
                    return false;
                }

                return hasStudyCapability(state, studyId, 'data.write');
            };
        },
        currentUserCanManageSomeStudy(state): boolean {
            return hasInstanceCapability(state, 'study.create')
                || hasCapabilityOnSomeStudy(state, 'study.configure')
                || hasCapabilityOnSomeStudy(state, 'access.manage');
        },
        // Deleting interviews of others, also together with their intakes.
        currentUserCanManageData(state) {
            return (studyId?: string): boolean => hasStudyCapability(state, studyId, 'data.manage');
        },
        currentUserCanManageStudy(state) {
            return (studyId?: string): boolean => hasStudyCapability(state, studyId, 'study.configure');
        },
        // Giving and taking access to the study, not managing accounts.
        currentUserCanManageUsers(state) {
            return (studyId?: string): boolean => hasStudyCapability(state, studyId, 'access.manage');
        },
        // Reading interviews and intakes, for example on the proband page.
        currentUserCanReadData(state) {
            return (studyId?: string): boolean => hasStudyCapability(state, studyId, 'data.read');
        },
        currentUserCanOpenStudy(state) {
            return (studyId?: string): boolean => hasStudyCapability(state, studyId, 'study.open_access');
        },
        currentUserCanReadUsers(state): boolean {
            return hasInstanceCapability(state, 'user.read');
        },
        currentUserCanView(state) {
            return (studyId?: string): boolean => hasStudyCapability(state, studyId, 'study.view');
        },
        // The user holds the capability, and only the deactivation of the study blocks it: the UI
        // says "study deactivated" then, not "no right".
        isCapabilitySuppressedByDeactivation(state) {
            return (studyId: string | undefined, capability: Capability): boolean => {
                if (!studyId || useStudyStore().isStudyActive(studyId)) {
                    return false;
                }

                const studyAccess = state.myAccess?.studies[studyId];
                // The access snapshot is loaded once: a study deactivated since then still lists
                // the capability as effective.
                return (studyAccess?.suppressed_by_deactivation.includes(capability) ?? false)
                    || (studyAccess?.capabilities.includes(capability) ?? false);
            };
        },
    },
})
