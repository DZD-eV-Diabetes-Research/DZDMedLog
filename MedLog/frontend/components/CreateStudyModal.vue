<script setup lang="ts">
import { object, string } from "yup";
import type { FormError } from "#ui/types";
import type { SchemaStudyCloneApi } from "#open-fetch-schemas/medlogapi";
import type { UForm } from "#components";
import { studyKeyHelpText } from "~/constants";
import { isFastAPIValidationError, isFetchError } from "~/type-helper";

const studyStore = useStudyStore();

interface Props {
  error?: unknown;
}

const props = withDefaults(defineProps<Props>(), {
  error: undefined,
});

const modelValue = defineModel<boolean>();

const emit = defineEmits<{
  // The name and the optional key, which creating and cloning a study both accept.
  createStudy: [newStudy: SchemaStudyCloneApi, cloneFromId?: string];
}>();

const items = [
  {
    label: 'Studienstruktur übernehmen',
    icon: 'i-heroicons-document-duplicate',
    defaultOpen: false,
    slot: 'clone-study'
  },
];

const availableStudiesOptions = computed(() => {
  const options: {
    label: string;
    value?: string;
  }[] = [{ label: 'Keine Auswahl', value: "" }];
  return options.concat(studyStore.allStudies
      .map(study => {
        return {
          label: study.display_name ?? 'N/A',
          value: study.id,
        };
      })
      .sort((a, b) => a.label.localeCompare(b.label))
  );
});

const form = useTemplateRef<typeof UForm>('createStudyForm');

// The fields are named like those of the request, so that a validation error of the server
// can be shown at the field it belongs to.
const state = reactive({
  display_name: "",
  key: "",
  studyIdToClone: "",
});
const fieldsOfRequest = ['display_name', 'key'];

const schema = object({
  display_name: string().max(128, "Der Name kann maximal 128 Zeichen lang sein").required("Bitte geben Sie den Namen der Studie an"),
  // Checked by the server, which knows the rule.
  key: string(),
  studyIdToClone: string().optional(),
});

const serverValidationErrors = computed(() => {
  const error = props.error;
  if (!(isFetchError(error) || isNuxtError(error)) || !isFastAPIValidationError(error.data)) {
    return [];
  }

  return error.data.detail ?? [];
});

const fieldErrorsOfServer = computed((): FormError[] => {
  return serverValidationErrors.value
      .filter(item => item.loc.length === 2 && item.loc[0] === 'body' && fieldsOfRequest.includes(String(item.loc[1])))
      .map(item => ({ path: String(item.loc[1]), message: item.msg }));
});

// An error that belongs to no field, such as a taken name or key (409), stays above the form.
const errorAboveForm = computed(() => {
  const isEveryErrorShownAtAField = fieldErrorsOfServer.value.length > 0
      && fieldErrorsOfServer.value.length === serverValidationErrors.value.length;
  return isEveryErrorShownAtAField ? undefined : props.error;
});

watch(fieldErrorsOfServer, (fieldErrors) => {
  form.value?.setErrors(fieldErrors);
});

function onClose() {
  modelValue.value = false;
}

function createStudy() {
  // Without a key the server derives one from the name.
  const key = state.key.trim();
  emit(
      "createStudy",
      { display_name: state.display_name.trim(), key: key === "" ? undefined : key },
      state.studyIdToClone === "" ? undefined : state.studyIdToClone,
  );
}

watch(modelValue, (isOpen) => {
  // Reset form state on visibility change
  if (isOpen) {
    state.display_name = "";
    state.key = "";
    state.studyIdToClone = "";
  }
})
</script>

<template>
  <DZDUIModal v-model="modelValue" :error="errorAboveForm" :ui="{ width: 'w-full sm:max-w-lg' }" title="Studie anlegen">
    <slot name="error" />

    <UForm ref="createStudyForm" :schema="schema" :state="state" class="space-y-4 mt-2" @submit="createStudy">
      <UFormGroup label="Name der Studie" name="display_name" required>
        <UInput v-model="state.display_name" autofocus required />
      </UFormGroup>

      <UFormGroup
          label="Schlüssel"
          name="key"
          :help="studyKeyHelpText + ' Leer gelassen, wird er aus dem Namen gebildet.'"
      >
        <UInput v-model="state.key" class="font-mono" autocomplete="off" />
      </UFormGroup>

      <UAccordion :items="items" color="gray" variant="solid">
        <template #clone-study>
          <div class="px-4">
            <p class="mb-2">
              Optional kann die Struktur einer anderen Studie übernommen werden.
              Dies umfasst Einstellungen zur Probanden-ID, die Einstellung zum vereinfachten Rechtekonzept sowie Namen und Reihenfolge der Events.
              Es werden keine Daten oder individuellen Berechtigungen übernommen.
            </p>
            <UFormGroup label="Struktur dieser Studie übernehmen" name="studyIdToClone">
              <USelectMenu
                  v-model="state.studyIdToClone"
                  :options="availableStudiesOptions"
                  placeholder="Studie auswählen"
                  value-attribute="value"
                  option-attribute="label"
                  :searchable="true"
              />
            </UFormGroup>
          </div>
        </template>
      </UAccordion>

      <div class="flex justify-between">
        <UButton label="Abbrechen" color="gray" variant="outline" @click.prevent="onClose" />
        <UButton type="submit" label="Studie anlegen" />
      </div>
    </UForm>
  </DZDUIModal>
</template>

<style scoped>

</style>
