import type { SchemaStudyAccessEntryRead } from "#open-fetch-schemas/medlogapi";

export async function useGetStudyAccessList(studyId: string): Promise<SchemaStudyAccessEntryRead[]> {
    const { $medlogapi } = useNuxtApp();

    const accessList = await $medlogapi("/api/study/{study_id}/access", {
        path: {
            study_id: studyId,
        },
        query: {
            // 0 lifts the page limit: the screen shows everyone with access at once.
            limit: 0,
        },
    });

    return accessList.items;
}
