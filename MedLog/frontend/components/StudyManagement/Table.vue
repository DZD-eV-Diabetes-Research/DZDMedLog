<script setup lang="ts">
import type { SchemaStudyApiRead } from '#open-fetch-schemas/medlogapi'

const accessStore = useAccessStore()

const columns = [{
  key: 'display_name',
  label: 'Name',
  sortable: true,
  rowClass: 'max-w-64 break-all',
}, {
  key: 'active',
  label: 'Aktiv'
}, {
  key: 'protection',
  label: 'Rechtekonzept'
}, {
  key: 'actions'
}]

defineProps({
  loading: { type: Boolean, default: false },
  studies: { type: Array as () => SchemaStudyApiRead[], default: () => [] },
});

const sort = ref<{
  column: string;
  direction: "asc" | "desc";
}>({
  column: 'display_name',
  direction: 'asc'
})

// Whether access is managed by the identity provider no longer decides this: a study partly
// managed there can still get grants in DZDMedLog, and admins can add emergency grants in idp mode.
function currentUserCanGrantOnStudy(study: SchemaStudyApiRead): boolean {
  return accessStore.listStudyRolesCurrentUserCanGrant(study.id).length > 0
}
</script>

<template>
  <UTable :rows="studies" :columns="columns" :loading="loading" :sort="sort">
    <template #display_name-data="{ row } : { row: SchemaStudyApiRead }">
      {{ row.display_name }}
      <small class="block font-mono" title="Schlüssel der Studie">{{ row.key }}</small>
    </template>

    <template #active-data="{ row } : { row: SchemaStudyApiRead }">
      <UIcon
          :name="row.deactivated ? 'i-heroicons-x-circle-solid' : 'i-heroicons-check-circle-solid'"
          class="text-xl"
          :class="row.deactivated ? 'text-red-500' : 'text-green-500'"
      />
    </template>

    <template #protection-data="{ row } : { row: SchemaStudyApiRead }">
      <UIcon
          :name="row.no_permissions ? 'i-heroicons-lock-open-solid' : 'i-heroicons-lock-closed-solid'"
          :title="row.no_permissions ? 'Interviews können von allen angemeldeten Nutzenden durchgeführt werden' : 'Jeglicher Zugriff muss geregelt werden'"
          class="text-xl"
      />
    </template>

    <template #actions-data="{ row } : { row: SchemaStudyApiRead }">
      <UButton
          :to="`/manage/studies/${row.id}`"
          label="Bearbeiten"
          icon="i-heroicons-pencil"
          variant="outline"
          color="gray"
          class="mr-2"
          :disabled="!accessStore.currentUserCanManageStudy(row.id)"
      />
      <UButton
          :to="`/manage/studies/${row.id}/events`"
          label="Events verwalten"
          icon="i-heroicons-calendar-days"
          variant="outline"
          color="gray"
          class="mr-2"
          :disabled="!accessStore.currentUserCanManageStudy(row.id)"
      />
      <UButton
          :to="`/manage/studies/${row.id}/access`"
          :label="currentUserCanGrantOnStudy(row) ? 'Zugriff bearbeiten' : 'Zugriff ansehen'"
          icon="i-heroicons-key-solid"
          variant="outline"
          color="gray"
          class="mr-2"
          :disabled="!accessStore.currentUserCanManageUsers(row.id)"
      />
      <UButton
          :to="`/studies/${row.id}/export`"
          label="Datenexport"
          icon="i-heroicons-cloud-arrow-down"
          variant="outline"
          color="gray"
          :disabled="!accessStore.currentUserCanExport(row.id)"
      />
    </template>
  </UTable>
</template>

<style scoped>
:deep(td:first-child) {
  /* Override the white-space breaking for the first column  */
  white-space: unset;
}
</style>
