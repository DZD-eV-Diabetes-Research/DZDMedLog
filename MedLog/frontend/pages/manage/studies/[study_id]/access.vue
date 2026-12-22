<script setup lang="ts">
import {
  computed,
  onMounted,
  ref,
  useRoute,
  useStudyStore,
  useToast,
} from "#imports";
import type { SchemaStudyAccessEntryRead } from "#open-fetch-schemas/medlogapi";

const configStore = useConfigStore();
const route = useRoute();
const studyPermissionStore = useStudyPermissionStore();
const studyStore = useStudyStore();
const toast = useToast();

const studyId = computed(() => route.params.study_id as string);
const currentStudy = computed(() => studyStore.getStudy(studyId.value));
const isStudyAccessManaged = computed(() => {
  return configStore.branding.disableUiPermissionManagement || currentStudy.value?.is_oidc_permission_managed === true
})

const loading = ref(true);
const accessEntries = ref<SchemaStudyAccessEntryRead[]>([]);

async function loadAccessEntries() {
  loading.value = true;
  try {
    accessEntries.value = await useGetStudyAccessList(studyId.value);
  } catch (error) {
    toast.add({
      title: "Konnte Zugriffsrechte nicht laden",
      description: useGetErrorMessage(error),
    });
  } finally {
    loading.value = false;
  }
}

onMounted(async () => {
  await loadAccessEntries();
});
</script>

<template>
  <section v-if="studyPermissionStore.currentUserCanManageUsers(studyId)" class="container w-11/12 lg:w-8/12 xl:w-6/12 mx-auto mt-8">
    <div class="flex justify-center break-all mb-4 relative items-center">
      <div class="absolute left-0">
        <UButton
            to="/manage/studies"
            label="Zurück"
            title="Zur Studienverwaltung"
            variant="outline"
            color="gray"
            icon="i-heroicons-arrow-left-circle"
        />
      </div>
      <h1 class="text-4xl font-normal text-center w-8/12">
        Zugriffsrechte für {{ studyStore.nameForStudy(studyId) }}
      </h1>
    </div>

    <WarningMessage
        title="Nur Ansicht"
        message="Zugriffsrechte können hier derzeit nur eingesehen, aber nicht vergeben oder entzogen werden."
        class="mb-4"
    />
    <WarningMessage
        v-if="currentStudy?.no_permissions"
        title="Offene Studie"
        message="Alle angemeldeten Benutzer haben Zugriff auf diese Studie, auch wenn sie hier nicht einzeln aufgeführt sind."
        class="mb-4"
    />
    <WarningMessage
        v-if="isStudyAccessManaged"
        title="Externe Rechteverwaltung aktiv"
        message="Für diese Studie werden die individuellen Zugriffsrechte automatisch auf Basis von OIDC-Gruppen vergeben."
        class="mb-4"
    />

    <StudyPermissionManagementTable :entries="accessEntries" :loading="loading" />
  </section>
  <section v-else class="container w-11/12 lg:w-8/12 xl:w-6/12 mx-auto mt-8">
    <ErrorMessage
        title="Keine Berechtigung"
        message="Ihnen fehlt die Berechtigung für diese Seite"
    />
  </section>
</template>
