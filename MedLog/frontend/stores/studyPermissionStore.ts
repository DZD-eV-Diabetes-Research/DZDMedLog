// The rights of the current user, as the server computes them (`GET /api/user/me/access`).
// Pages and components ask the getters below what the user may do; they never look at roles.
// Hiding a control is only a convenience: the server checks every request again.

import { defineStore } from '#imports'
import type { SchemaMyAccessRead } from "#open-fetch-schemas/medlogapi";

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

interface StudyPermissionStoreState {
    myAccess: SchemaMyAccessRead | null,
}

function hasStudyCapability(state: StudyPermissionStoreState, studyId: string | undefined, capability: Capability): boolean {
    if (!studyId) {
        return false;
    }

    // The capabilities of a study already include those of grants on all studies and of
    // instance roles, and leave out those a deactivated study blocks.
    const studyAccess = state.myAccess?.studies[studyId];
    return studyAccess?.capabilities.includes(capability) ?? false;
}

function hasInstanceCapability(state: StudyPermissionStoreState, capability: Capability): boolean {
    return state.myAccess?.instance.capabilities.includes(capability) ?? false;
}

function hasCapabilityOnSomeStudy(state: StudyPermissionStoreState, capability: Capability): boolean {
    if (!state.myAccess) {
        return false;
    }

    return state.myAccess.all_studies.capabilities.includes(capability)
        || Object.values(state.myAccess.studies).some(studyAccess => studyAccess.capabilities.includes(capability));
}

export const useStudyPermissionStore = defineStore('StudyPermissionStore', {

    state: (): StudyPermissionStoreState => ({
        myAccess: null,
    }),
    actions: {
        async loadAccessOfCurrentUser() {
            this.myAccess = await useGetMyAccess();
        },
    },
    getters: {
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
        currentUserCanManageStudy(state) {
            return (studyId?: string): boolean => hasStudyCapability(state, studyId, 'study.configure');
        },
        // Giving and taking access to the study, not managing accounts.
        currentUserCanManageUsers(state) {
            return (studyId?: string): boolean => hasStudyCapability(state, studyId, 'access.manage');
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
    },
})
