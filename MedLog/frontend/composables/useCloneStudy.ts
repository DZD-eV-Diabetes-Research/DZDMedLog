import type { SchemaStudyApiRead, SchemaStudyCloneApi } from "#open-fetch-schemas/medlogapi";

export async function useCloneStudy(sourceStudyId: string, newStudy: SchemaStudyCloneApi): Promise<SchemaStudyApiRead> {
    const { $medlogapi } = useNuxtApp();

    return await $medlogapi("/api/study/{study_id}/clone", {
        method: "POST",
        path: {
            study_id: sourceStudyId,
        },
        body: newStudy,
    });
}
