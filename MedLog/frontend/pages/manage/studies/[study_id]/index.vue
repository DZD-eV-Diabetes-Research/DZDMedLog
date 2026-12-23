<script setup lang="ts">
import type { SchemaStudyApiRead, SchemaStudyUpdate } from "#open-fetch-schemas/medlogapi";
import type { StudyFormSchema } from "~/components/StudyManagement/Form.vue";
import { isNormalizationChangeError } from "~/type-helper";
import { ConfirmationModal } from "#components";
import type { StudyChangeConfirmations } from "~/composables/usePatchStudy";

const modal = useModal();
const route = useRoute();
const accessStore = useAccessStore();
const studyStore = useStudyStore();
const toast = useToast();

const studyId = route.params.study_id as string;

const studyToEdit = ref<SchemaStudyApiRead>();

async function onCancel() {
  await navigateTo('/manage/studies');
}

function isKeyChanged(data: StudyFormSchema): boolean {
  return studyToEdit.value !== undefined && (data.key ?? "").trim() !== studyToEdit.value.key;
}

interface ConfirmationTexts {
  title?: string;
  description: string;
  confirmLabel?: string;
}

// Resolves once the dialog has left the screen. Nuxt UI has one shared modal: a dialog opened
// while the previous one is still leaving does not react to its buttons, which happens when the
// key change is confirmed and the server then asks to confirm the normalization change.
function askForConfirmation(texts: ConfirmationTexts): Promise<boolean> {
  return new Promise((resolve) => {
    let isConfirmed = false;
    modal.open(ConfirmationModal, {
      ...texts,
      isDangerousToConfirm: true,
      onCancel: modal.close,
      onConfirm: async () => {
        isConfirmed = true;
        await modal.close();
      },
      onAfterLeave: () => resolve(isConfirmed),
    });
  });
}

async function onSubmit(data: StudyFormSchema): Promise<void> {
  if (!isKeyChanged(data)) {
    // The key is left out, so that saving needs no right to change it.
    await saveStudy({ ...data, key: undefined }, {});
    return;
  }

  const newKey = (data.key ?? "").trim();
  const isKeyChangeConfirmed = await askForConfirmation({
    title: "Schlüssel der Studie ändern?",
    description: `Der Schlüssel ändert sich von „${studyToEdit.value?.key}“ zu „${newKey}“. `
        + "Konfiguration, die den alten Schlüssel nennt, etwa die Zuordnung von Gruppen des Identity Providers zu dieser Studie, "
        + "greift danach nicht mehr und muss angepasst werden.",
    confirmLabel: "Schlüssel ändern",
  });
  if (isKeyChangeConfirmed) {
    await saveStudy({ ...data, key: newKey }, { confirmKeyChange: true });
  }
}

async function saveStudy(study: SchemaStudyUpdate, confirmations: StudyChangeConfirmations): Promise<void> {
  try {
    const updatedStudy = await usePatchStudy(studyId, study, confirmations);
    studyStore.upsertStudy(updatedStudy);
    await navigateTo('/manage/studies')
  } catch (error) {
    if (isNormalizationChangeError(error)) {
      const isNormalizationChangeConfirmed = await askForConfirmation({
        description: `Das Ändern der Normalisierung kann dazu führen, dass Probanden bei Suchvorgängen stillschweigend zusammengeführt oder aufgeteilt werden. Rückwirkend findet keine Anpassung der Probanden-IDs statt. Es wurden bereits ${error.data.detail.affected_interview_count} Interviews für diese Studie geführt.`,
      });
      if (isNormalizationChangeConfirmed) {
        await saveStudy(study, { ...confirmations, confirmNormalizationChange: true });
      }
      return;
    }
    toast.add({
      title: "Fehler beim Speichern",
      description: useGetErrorMessage(error),
    });
  }
}

onBeforeMount(async () => {
  studyToEdit.value = studyStore.getStudy(studyId);
});
</script>

<template>
  <section v-if="accessStore.currentUserCanManageStudy(studyId)" class="container w-11/12 lg:w-8/12 xl:w-6/12 mx-auto mt-8">
    <h1 class="text-4xl font-normal text-center mb-4">Studie bearbeiten</h1>

    <StudyManagementForm
        :initial-state="studyToEdit"
        :is-no-permission-blocked="!accessStore.currentUserCanOpenStudy(studyId)"
        :is-key-change-blocked="!accessStore.currentUserCanGrantGlobalRoles"
        @cancel="onCancel"
        @save="onSubmit"
    />
  </section>
  <section v-else class="container w-11/12 lg:w-8/12 xl:w-6/12 mx-auto mt-8">
    <ErrorMessage
        title="Keine Berechtigung"
        message="Ihnen fehlt die Berechtigung für diese Seite"
    />
  </section>
</template>

<style scoped>

</style>
