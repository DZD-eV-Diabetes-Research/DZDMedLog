import type { SchemaStudyApiRead, SchemaStudyUpdate } from "#open-fetch-schemas/medlogapi";

// Changes the server only makes after an explicit confirmation, because they affect more than
// this request.
export interface StudyChangeConfirmations {
    // Proband IDs of existing interviews are matched differently afterwards.
    confirmNormalizationChange?: boolean;
    // Configuration that references the old key, such as the OIDC study mapping, stops matching.
    confirmKeyChange?: boolean;
}

export async function usePatchStudy(
    studyId: string,
    study: SchemaStudyUpdate,
    confirmations: StudyChangeConfirmations = {},
): Promise<SchemaStudyApiRead> {
    const { $medlogapi } = useNuxtApp();

    return await $medlogapi("/api/study/{study_id}", {
        method: "PATCH",
        path: {
            study_id: studyId,
        },
        body: study,
        query: {
            confirm_normalization_change: confirmations.confirmNormalizationChange || undefined,
            confirm_key_change: confirmations.confirmKeyChange || undefined,
        },
    });
}
