import type { SchemaStudyApiRead, SchemaStudyCreateApi } from "#open-fetch-schemas/medlogapi";

export async function useCreateStudy(study: SchemaStudyCreateApi): Promise<SchemaStudyApiRead> {
    const { $medlogapi } = useNuxtApp();

    // Leave `no_permissions` out: the server then uses the configured default, while a differing
    // value would need the right to grant global access.
    return await $medlogapi("/api/study", {
        method: "POST",
        body: study,
    });
}
