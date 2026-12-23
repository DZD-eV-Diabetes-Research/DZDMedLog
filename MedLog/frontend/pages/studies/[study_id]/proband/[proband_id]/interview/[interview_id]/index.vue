<template>
  <div class="mt-4 max-w-6xl mx-auto">
    <div v-if="loading">
      <UProgress animation="carousel" />
    </div>

    <ErrorMessage v-else-if="error" :error="error" />

    <div v-else class="flex flex-col self-center justify-center gap-4 mt-4 max-w-6xl mx-auto">
      <WarningMessage
          v-if="accessStore.isCapabilitySuppressedByDeactivation(studyId, 'data.write')"
          title="Studie deaktiviert"
          message="Die Interviews einer deaktivierten Studie können nicht geändert werden."
      />

      <UCard id="interview-meta-box">
        <div class="flex flex-row justify-between items-start space-x-4 break-words">
          <div class="py-1.5" style="max-width: 25%">
            <dl>
              <dt>Studie</dt>
              <dd>{{ studyStore.nameForStudy(studyId) || 'N/A' }}</dd>
            </dl>
          </div>

          <div class="py-1.5" style="max-width: 25%">
            <dl>
              <dt>Event</dt>
              <dd>{{ eventStore.nameForEvent(eventId) || 'N/A' }}</dd>
              <template v-if="event?.event_type_mode">
                <dt>Erhebungsmodus</dt>
                <dd v-if="interview?.event_type">{{ interview.event_type }}</dd>
                <dd v-else class="text-orange-500 font-semibold">nicht festgelegt</dd>
              </template>
            </dl>
          </div>

          <div class="" style="word-break: break-word; max-width: 25%">
            <dl>
              <dt>Probanden-ID</dt>
              <dd>
                <UButton
                  :to="`/studies/${studyId}/proband/${probandId}`"
                  :label="`${probandId ?? '???'}`"
                  class="text-lg p-0"
                  variant="link"
                  icon="i-heroicons-arrow-right-circle"
                  trailing
                />
              </dd>
              <dt>Medikamente eingenommen?</dt>
              <dd v-if="interview?.proband_has_taken_meds">
                Ja
                <span v-if="takenMedsWithoutIntakes" class="text-orange-500 font-semibold">
                  (noch keine Medikamente erfasst)
                </span>
              </dd>
              <dd v-else>Nein</dd>
            </dl>
          </div>

          <div class="py-1.5 text-end flex flex-col items-end gap-2" style="max-width: 25%">
            <dl>
              <dt>Beginn</dt>
              <dd>
                <DateTime v-if="interview?.interview_start_time_utc" :datetime="interview.interview_start_time_utc" />
                <span v-else>??</span>
              </dd>
              <dt>Ende</dt>
              <dd>
                <DateTime v-if="interview?.interview_end_time_utc" :datetime="interview.interview_end_time_utc" />
                <span v-else>&mdash;</span>
              </dd>
            </dl>
          </div>
        </div>

        <template v-if="accessStore.currentUserCanInterview(studyId)" #footer>
          <div class="flex flex-row justify-between items-start">
            <InterviewEditButtonGroup
                :delete-state="deleteInterviewState"
                :self-delete-until="selfDeleteUntil"
                @edit="editInterviewModalVisible = true"
                @delete="deleteInterviewModalVisible = true"
            />
            <UTooltip
                text="Das Interview wurde bereits abgeschlossen."
                :popper="{ arrow: true }"
                :prevent="interview?.interview_end_time_utc === null"
            >
              <InterviewEndButtonGroup
                  :end-interview-callback="endInterview"
                  :start-date="$dayjs.utc(interview?.interview_start_time_utc).toDate()"
                  :disabled="interview?.interview_end_time_utc !== null"
              />
            </UTooltip>
          </div>
        </template>
      </UCard>

      <div v-if="accessStore.currentUserCanInterview(studyId)" class="grid grid-cols-2 gap-4">
        <UCard
          class="text-center"
          :class="{
            'bg-blue-100': drugsAvailableToCopy,
            'border-blue-400': drugsAvailableToCopy,
            'bg-gray-100': !drugsAvailableToCopy,
            'border-gray-400': !drugsAvailableToCopy,
          }"
          :ui="{
            header: {
              padding: 'pt-5 pb-2'
            },
            divide: '',
            body: {
              padding: 'py-4 sm:p-4 sm:px-6'
            },
          }"
        >
          <template #header>
            <h2 class="text-lg font-semibold">Medikamente übernehmen</h2>
          </template>

          <p v-if="!latestItems?.length">
            Es sind keine Medikamente aus einem früheren Interview verfügbar.
          </p>
          <p v-else-if="interview?.interview_end_time_utc">
            Keine Übernahme, da das Interview bereits abgeschlossen ist.
          </p>
          <p v-else-if="!drugsAvailableToCopy">
            Medikamentenübernahme nicht verfügbar
          </p>
          <p v-else>
            Datenübernahme aus dem zuletzt geführten Interview
          </p>

          <div class="text-center mt-2">
            <CopyPreviousDrugs
                :deactivated="!drugsAvailableToCopy"
                :on-update="onIntakesCreated"
            />
          </div>
        </UCard>
        <UCard
            class="bg-green-100 border-green-400 text-center"
            :ui="{
            header: {
              padding: 'pt-5 pb-2'
            },
            divide: '',
            body: {
              padding: 'py-4 sm:p-4 sm:px-6'
            },
          }"
        >
          <template #header>
            <h2 class="text-lg font-semibold">Einnahme erfassen</h2>
          </template>

          <p>
            Datenbankgestützte Erfassung von eingenommenen Medikamenten
          </p>
          <div class="text-center mt-2">
            <UButton
                class="justify-self-end"
                label="Medikament erfassen"
                icon="i-heroicons-plus"
                @click="openCreateIntakeModal"
            />
          </div>
        </UCard>
      </div>

      <IntakeHistory
        :intakes="intakes"
        :can-edit="accessStore.currentUserCanInterview(studyId)"
        :can-delete="accessStore.currentUserCanInterview(studyId)"
        title="Eingenommene Medikamente (dieses Interview)"
        @edit-intake="(intakeId: string) => openEditModal(intakeId)"
        @delete-intake="(row: object) => openDeleteModal(row)"
      />

      <!-- MODALS -->

      <ConfirmationModal
          v-model="deleteModalVisibility"
          confirm-label="Eintrag löschen"
          :is-dangerous-to-confirm="true"
          @cancel="deleteModalVisibility = false"
          @confirm="deleteIntake"
      >
        <template #description>
          <p class="break-all">
            Möchten Sie den Eintrag für
            <span class="font-semibold">{{ drugToDelete?.name ?? 'N/A' }}</span>
            wirklich löschen?
          </p>
        </template>
      </ConfirmationModal>
      <ConfirmationModal
          v-model="deleteInterviewModalVisible"
          confirm-label="Interview löschen"
          :question="deleteBlockedByIntakes ? '' : 'Möchten Sie das Interview wirklich löschen? Dies kann nicht rückgängig gemacht werden.'"
          :is-dangerous-to-confirm="true"
          :confirm-disabled="deleteBlockedByIntakes"
          @cancel="deleteInterviewModalVisible = false"
          @confirm="deleteInterview"
      >
        <template #description>
          <p>Dieses Interview wird gelöscht:</p>
          <dl class="grid grid-cols-[max-content_1fr] gap-x-4 mt-2">
            <dt class="font-semibold">Probanden-ID</dt>
            <dd class="break-all">{{ probandId }}</dd>
            <dt class="font-semibold">Event</dt>
            <dd class="break-words">{{ eventStore.nameForEvent(eventId) || 'N/A' }}</dd>
            <dt class="font-semibold">Erfasste Medikamente</dt>
            <dd>{{ intakes.length }}</dd>
          </dl>
          <p v-if="deleteBlockedByIntakes" class="mt-2 text-orange-500 font-semibold">
            Das Interview kann nicht gelöscht werden, solange Medikamente erfasst sind.
            Löschen Sie dazu zuerst die erfassten Medikamente.
          </p>
          <p v-else-if="intakes.length" class="mt-2 text-orange-500 font-semibold">
            Alle {{ intakes.length }} erfassten Medikamente dieses Interviews werden ebenfalls gelöscht.
          </p>
        </template>
      </ConfirmationModal>
      <ConfirmationModal
          v-model="takenMedsNoWarningVisible"
          title="Eingangsfrage mit „Nein“ beantwortet"
          confirm-label="Medikament erfassen"
          question="Möchten Sie trotzdem ein Medikament erfassen?"
          @cancel="takenMedsNoWarningVisible = false"
          @confirm="() => { takenMedsNoWarningVisible = false; createIntakeModalVisible = true; }"
      >
        <template #description>
          <p>
            Für dieses Interview wurde angegeben, dass keine Medikamente eingenommen wurden.
            Wenn Sie ein Medikament erfassen, wird die Antwort automatisch auf „Ja“ geändert.
          </p>
        </template>
      </ConfirmationModal>
      <InterviewNoIntakesWarningModal
          v-if="noIntakesWarning"
          v-model="noIntakesWarningVisible"
          :reason="noIntakesWarning.reason"
          :end-as-no-callback="endInterviewAsNotTakenMeds"
          @continue-editing="closeNoIntakesWarning(false)"
          @leave="closeNoIntakesWarning(true)"
      />
      <IntakeModal
          v-if="createIntakeModalVisible"
          v-model="createIntakeModalVisible"
          :form-submit-callback="saveIntake"
          @cancel="() => { createIntakeModalVisible = false }"
      />
      <IntakeModal
          v-if="editModalVisible"
          v-model="editModalVisible"
          :initial-state="intakeToEdit"
          :is-drug-editable="false"
          :form-submit-callback="saveEditIntake"
          @cancel="() => { editModalVisible = false }"
      />
      <InterviewEditModal
          v-if="editInterviewModalVisible && interview"
          v-model="editInterviewModalVisible"
          :interview="interview"
          :event-type-editable="eventTypeEditable"
          :event-type-options="eventTypeOptions"
          :default-event-type="event?.event_type"
          :has-intakes="intakes.length > 0"
          :submit-callback="saveInterview"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import type { IntakeFormSchema } from "~/components/Intake/Form.vue";
import type { DeleteInterviewState } from "~/components/Interview/EditButtonGroup.vue";
import { isFetchError } from "~/type-helper";
import { useDayjs } from '#dayjs'
import localizedFormat from 'dayjs/plugin/localizedFormat'
import {
  computed,
  navigateTo,
  onBeforeRouteLeave,
  onBeforeUnmount,
  onMounted,
  ref,
  useAsyncData,
  useDeleteIntake,
  useDeleteInterview,
  useEventStore,
  useGetIntake,
  useGetIntakesByStudyAndProband,
  useGetInterview,
  useGetInterviewsByStudyAndProband,
  useInterviewStore,
  useNuxtApp,
  useRoute,
  useStudyStore,
  useToast,
} from "#imports";
import type {
  SchemaIntakeCreateApi,
  SchemaIntakeDetailListItem,
  SchemaIntakeUpdate,
  SchemaInterviewRead,
  SchemaInterviewUpdateApi
} from "#open-fetch-schemas/medlogapi";

const route = useRoute();
const dayjs = useDayjs();
const configStore = useConfigStore();
const eventStore = useEventStore();
const interviewStore = useInterviewStore();
const accessStore = useAccessStore();
const studyStore = useStudyStore();
const toast = useToast();
const { $medlogapi } = useNuxtApp();

dayjs.extend(localizedFormat);

const interviewId = computed(() => route.params.interview_id as string);
const probandId = computed(() => route.params.proband_id as string);
const studyId = computed(() => route.params.study_id as string);

const error = ref();
const eventId = ref('');
const interview = ref<SchemaInterviewRead | null>();
const loading = ref(true);

const { data: latestItems, pending } = await useAsyncData(
  'latestItems',
  () => $medlogapi(
    '/api/study/{study_id}/proband/{proband_id}/interview/last/intake', {
      path: {
          study_id: studyId.value,
          proband_id: probandId.value,
        }
    }
  )
);

const drugsAvailableToCopy = computed(() => { return !pending.value && latestItems.value?.length && !loading.value && !interview.value?.interview_end_time_utc})

const createIntakeModalVisible = ref(false);
const takenMedsNoWarningVisible = ref(false);

function openCreateIntakeModal() {
  // Issue #409: creating an intake switches an interview answered "No" to "Yes", so say so first
  if (interview.value && !interview.value.proband_has_taken_meds) {
    takenMedsNoWarningVisible.value = true;
    return;
  }
  createIntakeModalVisible.value = true;
}

// Creating an intake switches an interview answered "No" to "Yes" (#404), so reload both
async function onIntakesCreated() {
  await Promise.all([loadIntakeList(), reloadInterview()]);
}

async function saveIntake(data: IntakeFormSchema) {
  const body: SchemaIntakeCreateApi = {
    administered_by_doctor: data.administered_by_doctor,
    as_needed_dose_unit: null,
    consumed_meds_today: data.consumed_meds_today,
    dose_per_day: data.dose_per_day,
    dose_per_day_unknown: data.dose_per_day_unknown,
    drug_id: data.drugId,
    intake_end_date: data.intake_end_date ? dayjs(data.intake_end_date).format("YYYY-MM-DD") : null,
    intake_end_date_option: data.endDateOption ?? null,
    intake_end_date_precision: data.intake_end_date ? (data.endDatePrecision ?? 'day') : null,
    intake_regular_or_as_needed: data.intake_regular_or_as_needed,
    intake_start_date: data.intake_start_date ? dayjs(data.intake_start_date).format("YYYY-MM-DD") : null,
    intake_start_date_option: data.startDateOption ?? null,
    intake_start_date_precision: data.intake_start_date ? (data.startDatePrecision ?? 'day') : null,
    is_activeingredient_equivalent_choice: data.is_activeingredient_equivalent_choice,
    regular_intervall_of_daily_dose: data.regular_intervall_of_daily_dose,
    source_of_drug_information: data.source_of_drug_information
  };

  if (body.intake_regular_or_as_needed === 'as needed') {
    body.dose_per_day = null;
    body.dose_per_day_unknown = false;
    body.regular_intervall_of_daily_dose = null;
  }

  if (body.intake_regular_or_as_needed === 'regular' && body.dose_per_day_unknown) {
    body.dose_per_day = null
  }

  await $medlogapi("/api/study/{study_id}/interview/{interview_id}/intake", {
    method: "POST",
    body: body,
    path: {
      study_id: studyId.value,
      interview_id: interviewId.value
    }
  });

  createIntakeModalVisible.value = false;
  await onIntakesCreated();
}

// Editform Modal

const editModalVisible = ref(false);
const intakeToEdit = ref<Partial<IntakeFormSchema>>();
const intakeIdToEdit = ref();

const intakes = ref<SchemaIntakeDetailListItem[]>([]);

async function openEditModal(intakeId: string) {
  intakeIdToEdit.value = intakeId;
  try {
    const intake = await useGetIntake(studyId.value, interviewId.value, intakeIdToEdit.value);

    intakeToEdit.value = {
      administered_by_doctor: intake.administered_by_doctor === null ? undefined : intake.administered_by_doctor,
      dose_per_day: intake.dose_per_day === null ? undefined : intake.dose_per_day,
      dose_per_day_unknown: intake.dose_per_day_unknown === true,
      drugId: intake.drug_id ?? "",
      source_of_drug_information: intake.source_of_drug_information === null ? undefined : intake.source_of_drug_information,
      intake_end_date: intake.intake_end_date ?? undefined,
      endDateOption: intake.intake_end_date_option ?? undefined,
      endDatePrecision: intake.intake_end_date_precision ?? undefined,
      intake_regular_or_as_needed: intake.intake_regular_or_as_needed === null ? undefined : intake.intake_regular_or_as_needed,
      regular_intervall_of_daily_dose: intake.regular_intervall_of_daily_dose === null ? undefined : intake.regular_intervall_of_daily_dose,
      is_activeingredient_equivalent_choice: intake.is_activeingredient_equivalent_choice,
      consumed_meds_today: intake.consumed_meds_today,
      intake_start_date: intake.intake_start_date ?? undefined,
      startDateOption: intake.intake_start_date_option ?? undefined,
      startDatePrecision: intake.intake_start_date_precision ?? undefined,
    }
  } catch (error) {
    toast.add({
      title: "Konnte Einnahme nicht abrufen",
      description: useGetErrorMessage(error),
    });
    return;
  }

  editModalVisible.value = true
}

async function saveEditIntake(data: IntakeFormSchema) {
  const body: SchemaIntakeUpdate = {
    administered_by_doctor: data.administered_by_doctor,
    as_needed_dose_unit: null,
    consumed_meds_today: data.consumed_meds_today,
    dose_per_day: data.dose_per_day,
    dose_per_day_unknown: data.dose_per_day_unknown,
    intake_end_date: data.intake_end_date ? dayjs(data.intake_end_date).format("YYYY-MM-DD") : null,
    intake_end_date_option: data.endDateOption ?? null,
    intake_end_date_precision: data.intake_end_date ? (data.endDatePrecision ?? 'day') : null,
    intake_regular_or_as_needed: data.intake_regular_or_as_needed,
    intake_start_date: data.intake_start_date ? dayjs(data.intake_start_date).format("YYYY-MM-DD") : null,
    intake_start_date_option: data.startDateOption ?? null,
    intake_start_date_precision: data.intake_start_date ? (data.startDatePrecision ?? 'day') : null,
    is_activeingredient_equivalent_choice: data.is_activeingredient_equivalent_choice,
    regular_intervall_of_daily_dose: data.regular_intervall_of_daily_dose,
    source_of_drug_information: data.source_of_drug_information
  };

  if (body.intake_regular_or_as_needed === 'as needed') {
    body.dose_per_day = null;
    body.dose_per_day_unknown = false;
    body.regular_intervall_of_daily_dose = null;
  }

  if (body.intake_regular_or_as_needed === 'regular' && body.dose_per_day_unknown) {
    body.dose_per_day = null
  }

  await $medlogapi('/api/study/{study_id}/interview/{interview_id}/intake/{intake_id}',
      {
        method: "PATCH",
        body: body,
        path: {
          study_id: studyId.value,
          interview_id: interviewId.value,
          intake_id: intakeIdToEdit.value,
        }
      }
  );

  editModalVisible.value = false;
  await loadIntakeList();
}

// Deleteform Modal

const deleteModalVisibility = ref(false);
const drugToDelete = ref();

async function openDeleteModal(row: object) {
  deleteModalVisibility.value = true;
  drugToDelete.value = row;
}

async function deleteIntake() {
  try {
    await useDeleteIntake(studyId.value, interviewId.value, drugToDelete.value.intakeId)
    deleteModalVisibility.value = false;
    await loadIntakeList();
  } catch (error) {
    toast.add({
      title: "Konnte Einnahme nicht löschen",
      description: useGetErrorMessage(error),
    });
  }
}

async function endInterview(date?: Date) {
  if (takenMedsWithoutIntakes.value) {
    noIntakesWarning.value = { reason: "end", endDate: date };
    return;
  }
  try {
    await interviewStore.endInterview(studyId.value, eventId.value, interviewId.value, date);
    leaveWithoutWarning.value = true;
    await navigateTo(`/studies/${studyId.value}/proband/${probandId.value}`);
  } catch (error) {
    toast.add({
      title: "Konnte Interview nicht beenden",
      description: useGetErrorMessage(error),
    })
  }
}

// Issue #409: warn when an interview answered "Yes" is completed or left without any intake

const takenMedsWithoutIntakes = computed(() => !!interview.value?.proband_has_taken_meds && intakes.value.length === 0);

// Set before navigating away after the interview was completed or deleted
const leaveWithoutWarning = ref(false);

const warnOnLeave = computed(() => {
  return !leaveWithoutWarning.value
      && !!interview.value
      && !interview.value.interview_end_time_utc
      && takenMedsWithoutIntakes.value
      && accessStore.currentUserCanInterview(studyId.value);
});

interface NoIntakesWarning {
  reason: "end" | "leave";
  // End of the interview chosen with "Interview nachträglich abschließen"
  endDate?: Date;
  // Lets the pending navigation go on (true) or cancels it (false)
  resolveLeave?: (leave: boolean) => void;
}

const noIntakesWarning = ref<NoIntakesWarning | null>(null);

const noIntakesWarningVisible = computed({
  get: () => noIntakesWarning.value !== null,
  set: (visible: boolean) => {
    if (!visible) {
      closeNoIntakesWarning(false);
    }
  },
});

function closeNoIntakesWarning(leave: boolean) {
  noIntakesWarning.value?.resolveLeave?.(leave);
  noIntakesWarning.value = null;
}

// Errors are shown by the warning modal
async function endInterviewAsNotTakenMeds() {
  const warning = noIntakesWarning.value;
  await interviewStore.endInterviewAsNotTakenMeds(studyId.value, eventId.value, interviewId.value, warning?.endDate);
  leaveWithoutWarning.value = true;
  toast.add({
    title: "Interview mit „Nein“ abgeschlossen",
    color: "green",
    icon: "i-heroicons-check-circle",
    timeout: 5000,
  });
  if (warning?.resolveLeave) {
    // Go on to where the interviewer wanted to go
    closeNoIntakesWarning(true);
  } else {
    noIntakesWarning.value = null;
    await navigateTo(`/studies/${studyId.value}/proband/${probandId.value}`);
  }
}

onBeforeRouteLeave(() => {
  if (!warnOnLeave.value) {
    return true;
  }
  // A second navigation while the warning is open replaces the first one
  noIntakesWarning.value?.resolveLeave?.(false);
  return new Promise<boolean>((resolve) => {
    noIntakesWarning.value = { reason: "leave", resolveLeave: resolve };
  });
});

// Closing or reloading the tab can only show the browser's own question
function warnBeforeUnload(event: BeforeUnloadEvent) {
  if (warnOnLeave.value) {
    event.preventDefault();
  }
}

onMounted(() => window.addEventListener("beforeunload", warnBeforeUnload));
onBeforeUnmount(() => window.removeEventListener("beforeunload", warnBeforeUnload));

// Issue #409: the creator can delete an interview without intakes only for a while, admins always

// Updated every minute, so the delete option is disabled once the self-delete window has passed
const now = ref(Date.now());
let nowTimer: ReturnType<typeof setInterval> | undefined;
onMounted(() => { nowTimer = setInterval(() => { now.value = Date.now(); }, 60_000); });
onBeforeUnmount(() => clearInterval(nowTimer));

// Not set when the window is 0 hours (only admins can delete), since a date would only confuse
const selfDeleteUntil = computed(() => {
  const until = interview.value?.self_delete_until_utc;
  const createdAt = interview.value?.created_at;
  if (!until || (createdAt && !dayjs.utc(until).isAfter(dayjs.utc(createdAt)))) {
    return null;
  }
  return until;
});

const deleteInterviewState = computed<DeleteInterviewState>(() => {
  if (accessStore.currentUserCanManageData(studyId.value)) {
    return "admin";
  }
  // The same for all interviewers: the server refuses those who did not create the interview and names the creator
  if (!selfDeleteUntil.value || !dayjs(now.value).isBefore(dayjs.utc(selfDeleteUntil.value))) {
    return "expired";
  }
  return "allowed";
});

// Only admins can delete an interview together with its intakes
const deleteBlockedByIntakes = computed(() => deleteInterviewState.value !== "admin" && intakes.value.length > 0);

const deleteInterviewModalVisible = ref(false);

async function deleteInterview() {
  // Close first: the confirm button of the modal only fires once
  deleteInterviewModalVisible.value = false;
  try {
    await useDeleteInterview(studyId.value, eventId.value, interviewId.value);
  } catch (error) {
    // The backend explains 403 (not allowed) and 409 (has intakes) in words meant for the user
    const isExplainedError = (isFetchError(error) || isNuxtError(error))
        && (error.statusCode === 403 || error.statusCode === 409);
    toast.add({
      title: "Konnte Interview nicht löschen",
      description: isExplainedError
          ? useGetErrorMessage(error)
          : "Beim Löschen des Interviews ist ein unerwarteter Fehler aufgetreten.",
    });
    return;
  }
  leaveWithoutWarning.value = true;
  toast.add({
    title: "Interview gelöscht",
    color: "green",
    icon: "i-heroicons-check-circle",
    timeout: 5000,
  });
  await navigateTo(`/studies/${studyId.value}/proband/${probandId.value}`);
}

const event = computed(() => eventStore.events.find(item => item.id === eventId.value));

// Issue #388: an interview created before its event got an event type has none yet,
// so it can be set once, even for a "fixed" event type
const eventTypeMissing = computed(() => {
  return !!event.value?.event_type_mode && !interview.value?.event_type;
});

const eventTypeEditable = computed(() => {
  const mode = event.value?.event_type_mode;
  return configStore.eventTypes.enabled
      && (mode === "default" || mode === "required_choice" || eventTypeMissing.value)
      && accessStore.currentUserCanInterview(studyId.value);
});

const eventTypeOptions = computed(() => {
  // The backend only accepts the event's own type for a "fixed" event type
  if (event.value?.event_type_mode === "fixed" && event.value.event_type) {
    return [{ label: event.value.event_type, value: event.value.event_type }];
  }
  const options = [...configStore.eventTypeOptions];
  // Keep the type of the interview selectable, even if it was removed from the server config
  const currentType = interview.value?.event_type;
  if (currentType && !configStore.eventTypes.eventTypes.includes(currentType)) {
    options.push({ label: `${currentType} (nicht mehr konfiguriert)`, value: currentType });
  }
  return options;
});

const editInterviewModalVisible = ref(false);

// Errors are shown by the modal
async function saveInterview(body: SchemaInterviewUpdateApi) {
  interview.value = await usePatchInterview(studyId.value, eventId.value, interviewId.value, body);
}

async function reloadInterview() {
  try {
    interview.value = await useGetInterview(studyId.value, eventId.value, interviewId.value);
  } catch (e) {
    error.value = new Error("Konnte Interview nicht laden", { cause: e });
  }
}

async function loadIntakeList() {
  try {
    intakes.value = await useGetIntakesByStudyAndProband(studyId.value, probandId.value, interviewId.value) ?? [];
  } catch (e) {
    error.value = new Error("Konnte Liste der Einnahmen nicht laden", { cause: e });
  }
}

onMounted(async () => {
  loading.value = true;
  try {
    await eventStore.loadAllEventsForStudy(studyId.value);
    await configStore.loadEventTypes();
    const interviewsForProband = await useGetInterviewsByStudyAndProband(studyId.value, probandId.value);
    const foundInterview = interviewsForProband.find(item => item.id === interviewId.value);
    if (!foundInterview) {
      error.value = new Error('Interview nicht gefunden');
      return;
    }
    eventId.value = foundInterview.event_id;
    interview.value = await useGetInterview(studyId.value, eventId.value, interviewId.value);
    await loadIntakeList();
  } catch (e) {
    error.value = e;
  } finally {
    loading.value = false;
  }
})

</script>


<style scoped>
#interview-meta-box dt {
  font-weight: bold;
  font-size: 0.9rem;
}
</style>
