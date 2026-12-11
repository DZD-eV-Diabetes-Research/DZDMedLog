<template>
  <section class="container w-11/12 lg:w-8/12 xl:w-6/12 mx-auto mt-8">
    <h1 class="text-4xl font-normal text-center mb-4">Probanden-ID <span class="font-mono">{{ probandId }}</span></h1>

    <div v-if="loading">
      <UProgress animation="carousel" />
    </div>

    <ErrorMessage v-else-if="errorMessage" :error="errorMessage" />

    <div v-else class="flex flex-col self-center justify-center gap-4 mt-4 max-w-6xl mx-auto">
      <UCard>
        <div class="flex flex-row justify-between items-start space-x-4">
          <div class="w-1/2 flex flex-col gap-4 items-center">
            <span class="font-semibold">Letztes abgeschlossenes Interview</span>
            <div v-if="lastInterview" class="text-center">
              <UButton
                  :to="`/studies/${studyId}/proband/${probandId}/interview/${lastInterview.id}`"
                  :label="eventStore.nameForEvent(lastInterview.event_id)"
                  class="text-lg"
                  variant="link"
                  icon="i-heroicons-arrow-right-circle"
                  trailing
              />
              <br>
              <span class="text-base">
                {{ $dayjs.utc(lastInterview.interview_start_time_utc).local().format('LLL') }}
              </span>
            </div>
            <span v-else class="text-lg">
              Keines
            </span>
          </div>

          <div class="w-1/2 flex flex-col gap-4 items-center">
            <span class="font-semibold">Interview starten</span>
            <WarningMessage
                v-if="!studyStore.isStudyActive(studyId)"
                title="Studie deaktiviert"
                message="Bei einer deaktivierten Studie können keine Interviews gestartet werden."
            />
            <WarningMessage
                v-else-if="!studyPermissionStore.currentUserCanInterview(studyId)"
                title="Keine Berechtigung"
                message="Ihnen fehlt die Berechtigung zum Starten neuer Interviews."
            />
            <WarningMessage
                v-else-if="eventStore.eventsForStudy(studyId).length === 0"
                title="Keine Events konfiguriert"
                message="Für diese Studie wurden noch keine Events konfiguriert. Legen Sie diese über die Studienverwaltung an oder fragen bei fehlenden Rechten die Studienadministration."
            />
            <UAlert
                v-else-if="currentInterview"
                title="Laufendes Interview"
                color="orange"
                variant="subtle"
                :ui="{ actions: 'flex flex-row justify-between mt-4', title: 'font-bold' }"
            >
              <template #description>
                Das Interview für das Event <span class="font-semibold font-mono">{{ eventStore.nameForEvent(currentInterview.event_id) || 'N/A' }}</span> wurde noch nicht abgeschlossen.
                Es wurde am {{ $dayjs.utc(currentInterview.interview_start_time_utc).local().format('LL') }}  gestartet.
                <br><br>
                Vor dem Start eines neuen Interviews muss das laufende Interview beendet sein.
              </template>
              <template #actions>
                <UTooltip
                    text="Es sind noch keine Medikamente erfasst."
                    :popper="{ arrow: true }"
                    :prevent="!disableQuickEndInterview"
                >
                  <InterviewEndButtonGroup
                      :end-interview-callback="endInterviewCallback"
                      :start-date="$dayjs.utc(currentInterview.interview_start_time_utc).toDate()"
                      :disabled="disableQuickEndInterview"
                  />
                </UTooltip>
                <UButton
                    label="Interview fortsetzen"
                    icon="i-heroicons-arrow-right-circle"
                    trailing
                    :to="`/studies/${studyId}/proband/${probandId}/interview/${currentInterview.id}`"
                />
              </template>
            </UAlert>
            <div v-else-if="eventsToStartOptions.length" class="flex flex-row gap-2">
              <USelect v-model="eventIdToStart" :options="eventsToStartOptions" />
              <USelect
                  v-if="eventTypeSelectable"
                  v-model="eventTypeToStart"
                  :options="eventTypeToStartOptions"
                  placeholder="Erhebungsmodus wählen ..."
                  title="Erhebungsmodus"
              />
              <UBadge
                  v-else-if="eventToStart?.event_type_mode === 'fixed'"
                  color="gray"
                  variant="soft"
                  title="Erhebungsmodus, für dieses Event fest vorgegeben"
              >
                {{ eventToStart.event_type }}
              </UBadge>
              <UButtonGroup orientation="horizontal">
                <UButton color="green" :disabled="!canStartInterview" @click="introModalVisible = true">
                  Interview starten
                </UButton>
                <UDropdown
                    :items="[[
                      {
                        label: 'Interview nachtragen',
                        slot: 'backdate-interview',
                        click: openBackdateModal,
                        disabled: !canStartInterview,
                      },
                    ]]"
                    :popper="{ placement: 'bottom-end' }"
                    :ui="{ item: { base: 'flex-col' } }"
                >
                  <UButton icon="i-heroicons-chevron-down-20-solid" color="green" />

                  <template #backdate-interview>
                    <span class="font-semibold text-left self-start">Interview nachtragen</span>
                    <small class="text-left">Ein bereits abgeschlossenes Interview nachträglich eintragen.</small>
                  </template>
                </UDropdown>
              </UButtonGroup>
            </div>
            <WarningMessage
                v-else
                title=""
                message="Alle Events wurden bereits bearbeitet, daher kann kein neues Interview gestartet werden."
            />
          </div>
        </div>
      </UCard>

      <UAccordion
        v-if="completedInterviews.length"
        :items="[{
          label: `Abgeschlossene Interviews (${completedInterviews.length})`,
          icon: 'i-heroicons-clipboard-document-check',
          slot: 'past-interviews',
        }]"
        color="emerald"
        variant="solid"
      >
        <template #past-interviews>
          <InterviewTable :interviews="completedInterviews" :study-id="studyId" class="" />
        </template>
      </UAccordion>

      <IntakeHistory :intakes="intakes" :show-event="true" />
    </div>
    <InterviewIntroModal v-model="introModalVisible" @start="startInterview" @cancel="introModalVisible = false" />
  </section>
</template>

<script setup lang="ts">
import {
  computed,
  navigateTo,
  onMounted,
  ref,
  useCreateInterview,
  useEventStore,
  useGetCurrentInterviewByStudyAndProband,
  useGetEventsByStudyAndProband,
  useGetIntakesByStudyAndProband,
  useGetInterviewsByStudyAndProband,
  useGetLastInterviewByStudyAndProband,
  useInterviewStore,
  useRoute,
  useToast,
} from "#imports";
import type {
  SchemaEventReadPerProband,
  SchemaIntakeDetailListItem,
  SchemaInterview
} from "#open-fetch-schemas/medlogapi";
import { useDayjs } from '#dayjs'
import localizedFormat from 'dayjs/plugin/localizedFormat'
import BackdateModal, { type BackdateFormSchema } from "~/components/Interview/BackdateModal.vue";

const dayjs = useDayjs();
const route = useRoute()
const configStore = useConfigStore()
const eventStore = useEventStore()
const interviewStore = useInterviewStore()
const modal = useModal()
const studyPermissionStore = useStudyPermissionStore()
const studyStore = useStudyStore()
const toast = useToast();

dayjs.extend(localizedFormat);

const currentInterview = ref<SchemaInterview>();
const errorMessage = ref();
const eventsForProband = ref<SchemaEventReadPerProband[]>([]);
const eventIdToStart = ref();
const eventTypeToStart = ref("");
const eventsToStartOptions = ref<{ label: string; value: string }[]>([]);
const intakes = ref<SchemaIntakeDetailListItem[]>([]);
const interviewsForProband = ref<SchemaInterview[]>([]);
const introModalVisible = ref(false);
const lastInterview = ref<SchemaInterview>();
const loading = ref(true);

const probandId = computed(() => route.params.proband_id as string);
const studyId = computed(() => route.params.study_id as string);
const completedInterviews = computed(() => {
  return interviewsForProband.value.filter(interview => interview.interview_end_time_utc !== null);
});

const eventToStart = computed(() => {
  return eventsForProband.value.find(event => event.id === eventIdToStart.value);
});

// Issue #388: for "fixed" the backend sets the type, without a mode the event does not track one
const eventTypeSelectable = computed(() => {
  const mode = eventToStart.value?.event_type_mode;
  return configStore.eventTypes.enabled && (mode === "default" || mode === "required_choice");
});

const eventTypeToStartOptions = computed(() => {
  const options = [...configStore.eventTypeOptions];
  // Keep the default of the event selectable, even if it was removed from the server config
  const defaultType = eventToStart.value?.event_type_mode === "default" ? eventToStart.value.event_type : undefined;
  if (defaultType && !configStore.eventTypes.eventTypes.includes(defaultType)) {
    options.push({ label: defaultType, value: defaultType });
  }
  return options;
});

const canStartInterview = computed(() => {
  if (!eventIdToStart.value) {
    return false;
  }
  return eventToStart.value?.event_type_mode !== "required_choice" || !!eventTypeToStart.value;
});

const disableQuickEndInterview = computed(() => {
  return currentInterview.value?.proband_has_taken_meds && intakes.value.filter(intake => intake.event.study_id == studyId.value).length === 0
})

watch(eventToStart, (event) => {
  eventTypeToStart.value = event?.event_type_mode === "default" ? (event.event_type ?? "") : "";
});

async function startInterview(hasTakenMeds: boolean, startDate?: Date, endDate?: Date) {
  try {
    // Only send a type the interviewer chose, the backend fills in the default of the event itself
    const eventType = eventTypeSelectable.value && eventTypeToStart.value !== eventToStart.value?.event_type
        ? eventTypeToStart.value || undefined
        : undefined;
    const interview = await useCreateInterview(studyId.value, eventIdToStart.value, probandId.value, hasTakenMeds, startDate, eventType)

    if (hasTakenMeds) {
      // Go ahead and conduct the interview
      await navigateTo(`/studies/${studyId.value}/proband/${probandId.value}/interview/${interview.id}`)
    } else {
      // No need to proceed, end the interview right away
      await endInterview(eventIdToStart.value, interview.id, endDate ?? startDate)
      introModalVisible.value = false
    }
  }
  catch (error) {
    toast.add({
      title: "Konnte Interview nicht anlegen",
      description: useGetErrorMessage(error),
    });
  }
}

async function endInterview(eventId: string, interviewId: string, endDate?: Date) {
  try {
    loading.value = true;
    await interviewStore.endInterview(studyId.value, eventId, interviewId, endDate);
    eventsForProband.value = await useGetEventsByStudyAndProband(studyId.value, probandId.value);
    interviewsForProband.value = await useGetInterviewsByStudyAndProband(studyId.value, probandId.value);
    currentInterview.value = await useGetCurrentInterviewByStudyAndProband(studyId.value, probandId.value);
    lastInterview.value = await useGetLastInterviewByStudyAndProband(studyId.value, probandId.value);
    fillInterviewStartSelector();
  } catch (error) {
    // e.g. the event requires an event type the interview does not have yet (issue #388)
    toast.add({
      title: "Konnte Interview nicht abschließen",
      description: useGetErrorMessage(error),
    });
  } finally {
    loading.value = false;
  }
}

async function endInterviewCallback(date?: Date) {
  if (currentInterview.value) {
    await endInterview(currentInterview.value.event_id, currentInterview.value.id, date)
  }
}

function fillInterviewStartSelector() {
  const sortedEvents = eventsForProband.value.sort((a, b) => {
    if (a.order_position === b.order_position) {
      return 0;
    }
    if (a.order_position === null || a.order_position === undefined) {
      return -1;
    }
    if (b.order_position === null || b.order_position === undefined) {
      return 1;
    }

    return a.order_position - b.order_position;
  });
  const untouchedEvents = sortedEvents.filter(item => item.proband_interview_count === 0);
  eventsToStartOptions.value = untouchedEvents.map(event => ({
    value: event.id,
    label: event.name ?? "",
  }));

  if (eventsToStartOptions.value.length > 0) {
    let nextEventId = eventsToStartOptions.value[0].value;

    if (lastInterview.value) {
      const eventForLastInterview = sortedEvents.find(event => event.id === lastInterview.value?.event_id)
      if (eventForLastInterview) {
        const nextEvent = untouchedEvents.find(event => {
          return (event.order_position ?? Number.MAX_SAFE_INTEGER) > (eventForLastInterview.order_position ?? Number.MAX_SAFE_INTEGER);
        })
        if (nextEvent) {
          nextEventId = nextEvent.id;
        }
      }
    }

    eventIdToStart.value = nextEventId;
  }
}

function openBackdateModal() {
  modal.open(BackdateModal, {
    submitCallback: async function (data: BackdateFormSchema) {
      await startInterview(data.proband_has_taken_meds, data.interview_start_time_utc, data.interview_end_time_utc)
    }
  });
}

onMounted(async () => {
  try {
    loading.value = true;
    await eventStore.loadAllEventsForStudy(studyId.value);
    await configStore.loadEventTypes();
    eventsForProband.value = await useGetEventsByStudyAndProband(studyId.value, probandId.value);
    interviewsForProband.value = await useGetInterviewsByStudyAndProband(studyId.value, probandId.value);
    currentInterview.value = await useGetCurrentInterviewByStudyAndProband(studyId.value, probandId.value);
    lastInterview.value = await useGetLastInterviewByStudyAndProband(studyId.value, probandId.value);
    intakes.value = await useGetIntakesByStudyAndProband(studyId.value, probandId.value) ?? [];

    fillInterviewStartSelector();
  } catch (error) {
    errorMessage.value = error;
  } finally {
    loading.value = false;
  }
})

</script>

<style scoped>

</style>
