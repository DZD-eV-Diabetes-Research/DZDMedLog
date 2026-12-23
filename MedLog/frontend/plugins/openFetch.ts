import {navigateTo} from "#imports";
import type {SchemaAccessDeniedResponse} from "#open-fetch-schemas/medlogapi";
import {isAccessDeniedResponse} from "~/type-helper";

// The requests that load the rights themselves: a refusal of one of them must not start another
// reload of the rights.
const accessLoadingRequests = ['/api/user/me/access', '/api/access/catalog'];

let reloadOfAccessInProgress: Promise<void> | null = null;

// The UI shows controls from a snapshot of the rights, loaded at login. When the server refuses
// for a missing right or a deactivated study, the snapshot no longer matches: reload it so that
// controls the user can not use any more disappear. The refusal itself is still reported where
// the action started.
function reloadAccessAfterRefusal(refusal: SchemaAccessDeniedResponse) {
    if (reloadOfAccessInProgress) {
        return;
    }

    const isStudyDeactivated = refusal.reason === 'study_deactivated' || refusal.study_deactivated === true;

    reloadOfAccessInProgress = (async () => {
        await useAccessStore().loadAccessOfCurrentUser();
        if (isStudyDeactivated) {
            await useStudyStore().loadAvailableStudies();
        }
    })()
        .catch((error: unknown) => {
            // Nothing for the user to act on: the next refusal or page load tries again.
            console.error("Reloading the rights after a refusal failed", error);
        })
        .finally(() => {
            reloadOfAccessInProgress = null;
        });
}

export default defineNuxtPlugin((nuxtApp) => {
    nuxtApp.hook('openFetch:onResponseError:medlogapi', async (context) => {
        if (context.response.status === 401 && context.request !== '/api/auth/logout') {
            await navigateTo('/login')
            return;
        }

        const refusal: unknown = context.response._data;
        if (isAccessDeniedResponse(refusal)
            && (refusal.reason === 'missing_capability' || refusal.reason === 'study_deactivated')
            && !accessLoadingRequests.includes(String(context.request))) {
            // Not awaited, so the caller gets its error without waiting for the reload.
            reloadAccessAfterRefusal(refusal);
        }
    })
})
