<template>
  <section v-if="accessStore.currentUserCanManageSomeStudy" class="container w-11/12 xl:w-8/12 mx-auto mt-8">
    <h1 class="text-4xl font-normal text-center mb-4">Studienverwaltung</h1>

    <p class="my-4 text-center text-gray-500">
      Hier können Studien, deren Events und Zugriffsberechtigungen verwaltet werden.
    </p>

    <div class="flex flex-row justify-end">
      <UButton
          label="Studie anlegen"
          icon="i-heroicons-plus"
          :disabled="!accessStore.currentUserCanCreateStudy"
          @click="openStudyModal()" />
    </div>

    <StudyManagementTable :studies="studyStore.allStudies"/>

    <CreateStudyModal v-model="createStudyModalVisible" :error="createStudyError" @create-study="createStudy" />
  </section>
  <section v-else class="container w-11/12 xl:w-8/12 mx-auto mt-8">
    <ErrorMessage
        title="Keine Berechtigung"
        message="Ihnen fehlt die Berechtigung für diese Seite"
    />
  </section>
</template>

<script setup lang="ts">
import {
  onMounted,
  ref,
  useStudyStore,
} from "#imports";
import type { SchemaStudyCloneApi } from "#open-fetch-schemas/medlogapi";

const accessStore = useAccessStore();
const studyStore = useStudyStore();

const createStudyModalVisible = ref(false);
const createStudyError = ref();

async function openStudyModal() {
  createStudyModalVisible.value = true
  createStudyError.value = ""
}

async function createStudy(newStudy: SchemaStudyCloneApi, cloneFromId?: string) {
  try {
    if (cloneFromId) {
      await studyStore.cloneStudy(cloneFromId, newStudy);
    } else {
      await studyStore.createStudy(newStudy);
    }

    createStudyModalVisible.value = false;
  } catch (error) {
    // A 409 can mean a taken name or a taken key; the server's text says which.
    createStudyError.value = error;
  }
}

onMounted(() => {
  studyStore.loadAvailableStudies();
});
</script>
