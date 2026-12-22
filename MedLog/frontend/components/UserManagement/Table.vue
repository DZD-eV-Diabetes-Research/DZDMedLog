<script setup lang="ts">
import { useDayjs } from "#dayjs";
import type { SchemaAccessGrantRead, SchemaUser } from '#open-fetch-schemas/medlogapi'

const dayjs = useDayjs();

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

const props = withDefaults(defineProps<{
  loading?: boolean;
  // Grants on the instance and on all studies, per user id
  globalGrantsByUserId?: Record<string, SchemaAccessGrantRead[]>;
  canGrantRoles?: boolean;
  users?: SchemaUser[];
  currentUser?: SchemaUser | null;
}>(), {
  loading: false,
  globalGrantsByUserId: () => ({}),
  canGrantRoles: false,
  users: () => [],
  currentUser: null,
});

defineEmits<{
  'activate-user': [ userId: string ]
  'deactivate-user': [ userId: string ]
  'grant-role': [ userId: string ]
  'revoke-grant': [ grant: SchemaAccessGrantRead ]
}>();

function labelOfGrant(grant: SchemaAccessGrantRead): string {
  const roleLabel = useGetRoleLabelWithScope(grant.role_label, grant.scope);
  if (!grant.expires_at) {
    return roleLabel;
  }

  return `${roleLabel}, bis ${dayjs.utc(grant.expires_at).local().format('L')}`;
}

// Deactivated accounts can not receive rights, and nobody grants rights to themselves.
function canReceiveRoles(user: SchemaUser): boolean {
  return props.canGrantRoles && !user.deactivated && user.id !== props.currentUser?.id;
}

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
      <div v-if="row.id && globalGrantsByUserId[row.id]?.length" class="flex flex-wrap gap-2">
        <UBadge
            v-for="grant in globalGrantsByUserId[row.id]"
            :key="grant.id"
            class="bg-white text-slate-500 border-2 border-slate-500 px-2 py-1 rounded-lg gap-1"
        >
          {{ labelOfGrant(grant) }}
          <UButton
              v-if="grant.revocable_by_me"
              icon="i-heroicons-x-mark-20-solid"
              color="gray"
              variant="link"
              size="2xs"
              :padded="false"
              :title="`${labelOfGrant(grant)} entziehen`"
              :aria-label="`${labelOfGrant(grant)} entziehen`"
              @click="$emit('revoke-grant', grant)"
          />
          <AccessManagementNotRevocableHint v-else :reason="grant.not_revocable_reason" />
        </UBadge>
      </div>
      <div v-else>&mdash;</div>
    </template>

    <template #actions-data="{ row } : { row: (SchemaUser & { name: string } )}">
      <div class="flex flex-col items-stretch gap-2">
        <UButton
            v-if="canReceiveRoles(row) && row.id"
            label="Rolle vergeben"
            icon="i-heroicons-key-solid"
            variant="outline"
            color="gray"
            @click="$emit('grant-role', row.id)"
        />
        <!-- The server refuses to deactivate the own account: shown, but disabled and explained -->
        <UTooltip
            v-if="!row.deactivated && row.id === currentUser?.id"
            text="Das eigene Konto kann nur eine andere Person deaktivieren."
            :ui="{ width: 'max-w-md' }"
        >
          <UButton
              label="Deaktivieren"
              icon="i-heroicons-x-circle-solid"
              variant="outline"
              color="gray"
              class="w-full"
              disabled
          />
        </UTooltip>
        <UButton
            v-else-if="!row.deactivated"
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
      </div>
    </template>
  </UTable>
</template>
