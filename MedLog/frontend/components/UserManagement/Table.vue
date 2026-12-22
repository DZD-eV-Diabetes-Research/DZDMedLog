<script setup lang="ts">
import type { SchemaUser } from '#open-fetch-schemas/medlogapi'

const columns = [{
  key: 'name',
  label: 'Name',
  sortable: true,
}, {
  key: 'active',
  label: 'Aktiv'
}, {
  key: 'email',
  label: 'Email'
}, {
  key: 'roles',
  label: 'Globale Rollen'
}, {
  key: 'actions'
}]

const props = defineProps({
  loading: { type: Boolean, default: false },
  // Labels of the roles on the instance and on all studies, per user id
  globalRoleLabelsByUserId: { type: Object as () => Record<string, string[]>, default: () => ({}) },
  users: { type: Array as () => SchemaUser[], default: () => [] },
  currentUser: { type: Object as () => SchemaUser | null, required: false, default: () => undefined },
});

defineEmits<{
  'activate-user': [ userId: string ]
  'deactivate-user': [ userId: string ]
}>();

const sort = ref<{
  column: string;
  direction: "asc" | "desc";
}>({
  column: 'name',
  direction: 'asc'
})

const rows = computed(() => {
  return props.users.map(user => {
    // Inject a computed name property into each user, needed for sorting
    return Object.assign(user, { name: user.display_name ?? user.user_name })
  });
});
</script>

<template>
  <UTable :rows="rows" :columns="columns" :loading="loading" :sort="sort">
    <template #name-data="{ row } : { row: (SchemaUser & { name: string } )}">
      <div class="flex flex-row items-center gap-2">
        {{ row.display_name ?? row.user_name }}
        <UBadge v-if="row.id === currentUser?.id" label="Das sind Sie" color="sky" variant="subtle" icon="i-heroicons-user-circle-solid" />
      </div>
      <small v-if="row.display_name" class="block">{{ row.user_name }}</small>
    </template>

    <template #active-data="{ row } : { row: (SchemaUser & { name: string } )}">
      <UIcon
          :name="row.deactivated ? 'i-heroicons-x-circle-solid' : 'i-heroicons-check-circle-solid'"
          class="text-xl"
          :class="row.deactivated ? 'text-red-500' : 'text-green-500'"
      />
    </template>

    <template #email-data="{ row } : { row: (SchemaUser & { name: string } )}">
      <div class="flex flex-col gap-1">
        {{ row.email }}
        <UTooltip v-if="!row.is_email_verified" text="Diese E-Mail-Adresse wurde nicht verifiziert">
          <UBadge label="Nicht verifiziert" color="orange" variant="subtle" icon="i-heroicons-exclamation-triangle" />
        </UTooltip>
      </div>
    </template>

    <template #roles-data="{ row } : { row: (SchemaUser & { name: string } )}">
      <div v-if="row.id && globalRoleLabelsByUserId[row.id]?.length" class="flex flex-wrap gap-2">
        <UBadge
            v-for="roleLabel in globalRoleLabelsByUserId[row.id]"
            :key="roleLabel"
            class="bg-white text-slate-500 border-2 border-slate-500 px-2 py-1 rounded-lg"
        >
          {{ roleLabel }}
        </UBadge>
      </div>
      <div v-else>&mdash;</div>
    </template>

    <template #actions-data="{ row } : { row: (SchemaUser & { name: string } )}">
      <UButton
          v-if="!row.deactivated"
          label="Deaktivieren"
          icon="i-heroicons-x-circle-solid"
          variant="outline"
          color="gray"
          @click="$emit('deactivate-user', row.id!)"
      />
      <UButton
          v-else-if="row.deactivated"
          label="Aktivieren"
          icon="i-heroicons-check-circle-solid"
          variant="outline"
          color="gray"
          @click="$emit('activate-user', row.id!)"
      />
    </template>
  </UTable>
</template>

<style scoped>

</style>
