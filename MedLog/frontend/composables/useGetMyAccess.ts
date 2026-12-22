import type { SchemaMyAccessRead } from "#open-fetch-schemas/medlogapi";

export async function useGetMyAccess(): Promise<SchemaMyAccessRead> {
    const { $medlogapi } = useNuxtApp();

    return await $medlogapi("/api/user/me/access");
}
