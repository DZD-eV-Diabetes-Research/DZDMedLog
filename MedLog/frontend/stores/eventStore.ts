import { defineStore } from '#imports'
import useGetEventsByStudy from "~/composables/useGetEventsByStudy";
import type { SchemaEvent } from "#open-fetch-schemas/medlogapi";

interface EventStore {
    eventsByStudy: Record<string, SchemaEvent[]>
}

export const useEventStore = defineStore('events', {
    state: (): EventStore => ({
        eventsByStudy: {},
    }),
    actions: {
        async loadAllEventsForStudy(studyId: string) {
            const events = await useGetEventsByStudy(studyId);

            this.eventsByStudy = {
                ...this.eventsByStudy,
                [studyId]: events,
            };
        }
    },
    getters: {
        events(state: EventStore): SchemaEvent[] {
            return Object.values(state.eventsByStudy).flat();
        },
        eventsForStudy(state: EventStore) {
            return (studyId: string): SchemaEvent[] => {
                return state.eventsByStudy[studyId] ?? [];
            }
        },
        nameForEvent(): (eventId: string) => string | undefined {
            return (eventId: string) => {
                const event = this.events.find(item => item.id === eventId);

                return event ? event.name : undefined;
            };
        }
    },
});
