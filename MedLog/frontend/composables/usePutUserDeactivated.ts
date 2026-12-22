import type { SchemaUser } from "#open-fetch-schemas/medlogapi";

export async function usePutUserDeactivated(userId: string, deactivated: boolean): Promise<SchemaUser> {
    const { $medlogapi } = useNuxtApp();

    return await $medlogapi("/api/user/{user_id}/deactivated", {
        method: "PUT",
        path: {
            user_id: userId,
        },
        body: {
            deactivated: deactivated,
        },
    });
}
