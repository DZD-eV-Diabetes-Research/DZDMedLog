import type { SchemaUserDirectoryEntry } from "#open-fetch-schemas/medlogapi";

export async function useGetUserDirectory(searchText: string, limit = 20): Promise<SchemaUserDirectoryEntry[]> {
    const { $medlogapi } = useNuxtApp();

    const directory = await $medlogapi("/api/user/directory", {
        query: {
            q: searchText || undefined,
            limit: limit,
        },
    });

    return directory.items;
}
