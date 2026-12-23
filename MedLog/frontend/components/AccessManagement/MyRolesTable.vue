<script setup lang="ts">
// One row per role of the current user, already labelled by the page.
export interface MyRoleRow {
  studyName?: string;
  isStudyDeactivated?: boolean;
  roleLabel: string;
  roleDescription?: string;
  scopeLabel: string;
  sourceLabel: string;
  expiresAt?: string;
}

const props = withDefaults(defineProps<{
  roles?: MyRoleRow[];
  isStudyShown?: boolean;
  loading?: boolean;
}>(), {
  roles: () => [],
  isStudyShown: false,
  loading: false,
});

// Per study every role applies to that study, so the scope is only worth a column without it.
const columns = computed(() => [
  ...(props.isStudyShown ? [{ key: 'studyName', label: 'Studie' }] : []),
  { key: 'roleLabel', label: 'Rolle' },
  ...(props.isStudyShown ? [] : [{ key: 'scopeLabel', label: 'Gilt für' }]),
  { key: 'sourceLabel', label: 'Herkunft' },
  { key: 'expiresAt', label: 'Gültig bis' },
]);
</script>

<template>
  <UTable :rows="roles" :columns="columns" :loading="loading" :empty-state="{ icon: 'i-heroicons-key', label: 'Keine Rollen' }">
    <template #studyName-data="{ row }: { row: MyRoleRow }">
      <div class="flex flex-row items-center gap-2">
        {{ row.studyName }}
        <UBadge v-if="row.isStudyDeactivated" icon="i-heroicons-archive-box" label="Deaktiviert" color="gray" size="xs" />
      </div>
    </template>

    <template #roleLabel-data="{ row }: { row: MyRoleRow }">
      {{ row.roleLabel }}
      <small v-if="row.roleDescription" class="block whitespace-normal text-gray-500">{{ row.roleDescription }}</small>
    </template>

    <template #expiresAt-data="{ row }: { row: MyRoleRow }">
      <DateTime v-if="row.expiresAt" :datetime="row.expiresAt" />
      <span v-else>unbegrenzt</span>
    </template>
  </UTable>
</template>
