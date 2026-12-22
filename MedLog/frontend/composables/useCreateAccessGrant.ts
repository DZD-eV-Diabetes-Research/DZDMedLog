import type { SchemaAccessGrantCreate, SchemaAccessGrantRead } from "#open-fetch-schemas/medlogapi";

export async function useCreateAccessGrant(grant: SchemaAccessGrantCreate): Promise<SchemaAccessGrantRead> {
    const { $medlogapi } = useNuxtApp();

    return await $medlogapi("/api/access/grants", {
        method: "POST",
        body: grant,
    });
}
