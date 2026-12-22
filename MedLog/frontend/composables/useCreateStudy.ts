import {useMedlogapi} from "#open-fetch";
import type {SchemaStudyApiRead} from "#open-fetch-schemas/medlogapi";

export default async function (name:string): Promise<SchemaStudyApiRead>{
    const { data, error } = await useMedlogapi("/api/study", {
        method: "POST",
        // `no_permissions` is left out on purpose: the server then uses the configured
        // default, while a differing value would need the right to grant global access.
        body: {
            display_name: name,
        },
    })

    if (error.value) {
        throw error.value;
    }

    if (!data.value) {
        throw new Error('No data returned.');
    }

    return data.value;
}
