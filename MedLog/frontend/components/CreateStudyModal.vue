<script setup lang="ts">
import { object, string } from "yup";
import type { SchemaStudyCloneApi } from "#open-fetch-schemas/medlogapi";
import { studyKeyHelpText } from "~/constants";

const studyStore = useStudyStore();

interface Props {
  error?: unknown;
}

withDefaults(defineProps<Props>(), {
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

const state = reactive({
  studyName: "",
  studyKey: "",
  studyIdToClone: "",
});

const schema = object({
  studyName: string().max(128, "Der Name kann maximal 128 Zeichen lang sein").required("Bitte geben Sie den Namen der Studie an"),
  // Checked by the server, which knows the rule.
  studyKey: string(),
  studyIdToClone: string().optional(),
});

function onClose() {
  modelValue.value = false;
}

function createStudy() {
  // Without a key the server derives one from the name.
  const studyKey = state.studyKey.trim();
  emit(
      "createStudy",
      { display_name: state.studyName.trim(), key: studyKey === "" ? undefined : studyKey },
      state.studyIdToClone === "" ? undefined : state.studyIdToClone,
  );
}

watch(modelValue, (isOpen) => {
  // Reset form state on visibility change
  if (isOpen) {
    state.studyName = "";
    state.studyKey = "";
    state.studyIdToClone = "";
  }
})
</script>

<template>
  <DZDUIModal v-model="modelValue" :error="error" :ui="{ width: 'w-full sm:max-w-lg' }" title="Studie anlegen">
    <slot name="error" />

    <UForm :schema="schema" :state="state" class="space-y-4 mt-2" @submit="createStudy">
      <UFormGroup label="Name der Studie" name="studyName" required>
        <UInput v-model="state.studyName" autofocus required />
      </UFormGroup>

      <UFormGroup
          label="Schlüssel"
          name="studyKey"
          :help="studyKeyHelpText + ' Leer gelassen, wird er aus dem Namen gebildet.'"
      >
        <UInput v-model="state.studyKey" class="font-mono" autocomplete="off" />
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
