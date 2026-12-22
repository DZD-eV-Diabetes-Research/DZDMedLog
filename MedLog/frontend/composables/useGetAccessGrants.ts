import type { SchemaAccessGrantRead, SchemaGrantScope } from "#open-fetch-schemas/medlogapi";

export async function useGetAccessGrants(scope: SchemaGrantScope): Promise<SchemaAccessGrantRead[]> {
    const { $medlogapi } = useNuxtApp();

    const grants = await $medlogapi("/api/access/grants", {
        query: {
            scope: scope,
            // 0 lifts the page limit: callers need every grant of the scope at once.
            limit: 0,
        },
    });

    return grants.items;
}
