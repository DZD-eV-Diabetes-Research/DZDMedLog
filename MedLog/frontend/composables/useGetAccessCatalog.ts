import type { SchemaAccessCatalogRead } from "#open-fetch-schemas/medlogapi";

export async function useGetAccessCatalog(): Promise<SchemaAccessCatalogRead> {
    const { $medlogapi } = useNuxtApp();

    return await $medlogapi("/api/access/catalog");
}
