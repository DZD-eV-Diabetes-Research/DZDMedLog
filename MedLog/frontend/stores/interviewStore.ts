import { defineStore, usePatchInterview  } from '#imports'
import type { SchemaInterview } from '#open-fetch-schemas/medlogapi';

interface InterviewsStore {
    interviews: SchemaInterview[]
}

export const useInterviewStore = defineStore('interviews', {
    state: (): InterviewsStore => ({
        interviews: [],
    }),
    actions: {
        async endInterview(studyId: string, eventId: string, interviewId: string, date?: Date) {
            await usePatchInterview(studyId, eventId, interviewId, {
                interview_end_time_utc: (date ?? new Date()).toISOString()
            });
        },
        // Issue #409: complete an interview answered "Yes" without intakes as "No" in one request
        async endInterviewAsNotTakenMeds(studyId: string, eventId: string, interviewId: string, date?: Date) {
            await usePatchInterview(studyId, eventId, interviewId, {
                proband_has_taken_meds: false,
                interview_end_time_utc: (date ?? new Date()).toISOString()
            });
        }
    },
});
