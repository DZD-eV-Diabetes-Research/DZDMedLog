<script setup lang="ts">
import { useDayjs } from "#dayjs";
import type { SchemaGrantScope, SchemaStudyAccessEntryRead } from "#open-fetch-schemas/medlogapi";
import { grantScopeLabels } from "~/constants";

const props = withDefaults(defineProps<{
  entries?: SchemaStudyAccessEntryRead[];
  loading?: boolean;
}>(), {
  entries: () => [],
  loading: false,
});

defineEmits<{
  revoke: [entry: SchemaStudyAccessEntryRead];
}>();

const dayjs = useDayjs();

const columns = [{
  key: 'holder',
  label: 'Name',
}, {
  key: 'role',
  label: 'Rolle',
}, {
  key: 'scope',
  label: 'Gilt für',
}, {
  key: 'source',
  label: 'Herkunft',
}, {
  key: 'expiresAt',
  label: 'Gültig bis',
}, {
  key: 'actions',
  label: '',
}];

const rows = computed(() => {
  return props.entries.map(entry => {
    return {
      holder: entry.holder_label,
      userName: entry.user && entry.user.display_name ? entry.user.user_name : null,
      role: entry.role_label,
      scope: grantScopeLabels[entry.scope as SchemaGrantScope] ?? entry.scope,
      source: useGetGrantSourceLabel(entry.source),
      expiresAt: entry.expires_at ? dayjs.utc(entry.expires_at).local().format('L LT') : null,
      // Rows of an open study or of a source outside DZDMedLog have no grant to revoke.
      isRevocable: entry.revocable_by_me && entry.grant_id !== null && entry.grant_id !== undefined,
      entry: entry,
    };
  });
});
</script>

<template>
  <UTable :rows="rows" :columns="columns" :loading="loading">
    <template #holder-data="{ row }">
      {{ row.holder }}
      <small v-if="row.userName" class="block">{{ row.userName }}</small>
    </template>

    <template #expiresAt-data="{ row }">
      <span v-if="row.expiresAt">{{ row.expiresAt }}</span>
      <span v-else>&mdash;</span>
    </template>

    <template #actions-data="{ row }">
      <UButton
          v-if="row.isRevocable"
          label="Entziehen"
          icon="i-heroicons-user-minus"
          color="red"
          variant="outline"
          @click="$emit('revoke', row.entry)"
      />
      <AccessManagementNotRevocableHint v-else :reason="row.entry.not_revocable_reason" />
    </template>
  </UTable>
</template>
