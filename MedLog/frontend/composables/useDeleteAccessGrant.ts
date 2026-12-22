export async function useDeleteAccessGrant(grantId: string, reason?: string): Promise<void> {
    const { $medlogapi } = useNuxtApp();

    await $medlogapi("/api/access/grants/{grant_id}", {
        method: "DELETE",
        path: {
            grant_id: grantId,
        },
        query: {
            reason: reason || undefined,
        },
    });
}
