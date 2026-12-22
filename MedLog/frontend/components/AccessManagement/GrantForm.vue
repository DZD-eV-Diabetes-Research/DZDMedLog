<script setup lang="ts">
import { useDayjs } from "#dayjs";
import type { SchemaAccessGrantCreate } from "#open-fetch-schemas/medlogapi";
import { mixed, object, string } from "yup";
import type { GrantableRole } from "~/stores/accessStore";

export interface UserOption {
  id: string;
  label: string;
}

const props = withDefaults(defineProps<{
  grantableRoles: GrantableRole[];
  isEmergencyGrantOnly?: boolean;
  // The study a role of scope `study` is granted on.
  studyId?: string;
  // The account to grant to. Without it, the form asks for one through `searchUsers`.
  userId?: string;
  searchUsers?: (searchText: string) => Promise<UserOption[]>;
  saving?: boolean;
}>(), {
  isEmergencyGrantOnly: false,
  studyId: undefined,
  userId: undefined,
  searchUsers: undefined,
  saving: false,
});

const emit = defineEmits<{
  save: [grant: SchemaAccessGrantCreate];
}>();

const dayjs = useDayjs();

interface GrantFormState {
  user?: UserOption;
  roleOptionKey?: string;
  expiresOn: string;
  reason: string;
}

const state = reactive<GrantFormState>({
  user: undefined,
  roleOptionKey: undefined,
  expiresOn: '',
  reason: '',
});

// The same role can be offered in two scopes, so an option is identified by both.
function keyOfRoleOption(grantableRole: GrantableRole): string {
  return `${grantableRole.scope}/${grantableRole.role.key}`;
}

const roleOptions = computed(() => {
  return props.grantableRoles.map(grantableRole => ({
    value: keyOfRoleOption(grantableRole),
    label: useGetRoleLabelWithScope(grantableRole.role.label, grantableRole.scope),
  }));
});

const selectedGrantableRole = computed(() => {
  return props.grantableRoles.find(grantableRole => keyOfRoleOption(grantableRole) === state.roleOptionKey);
});

// The grant runs through the chosen day, so today is the earliest possible end.
const earliestExpiryDate = computed(() => dayjs().format('YYYY-MM-DD'));

const schema = computed(() => object({
  user: props.userId ? mixed().optional() : mixed().required("Bitte wählen Sie einen Benutzer aus."),
  roleOptionKey: string().required("Bitte wählen Sie eine Rolle aus."),
  expiresOn: props.isEmergencyGrantOnly
      ? string().required("Ein Notfallzugang braucht ein Ablaufdatum.")
      : string(),
  reason: (props.isEmergencyGrantOnly
      ? string().trim().required("Ein Notfallzugang braucht eine Begründung.")
      : string()
  ).max(1024, "Die Begründung kann maximal 1024 Zeichen lang sein."),
}));

function onSubmit() {
  const grantableRole = selectedGrantableRole.value;
  const userId = props.userId ?? state.user?.id;
  if (!grantableRole || !userId) {
    // The schema requires both, so the form is not submitted without them.
    return;
  }

  emit('save', {
    user_id: userId,
    role: grantableRole.role.key,
    scope: grantableRole.scope,
    study_id: grantableRole.scope === 'study' ? props.studyId ?? null : null,
    expires_at: state.expiresOn ? dayjs(state.expiresOn).endOf('day').toISOString() : null,
    reason: state.reason.trim() || null,
  });
}
</script>

<template>
  <UForm :schema="schema" :state="state" class="space-y-4" @submit="onSubmit">
    <WarningMessage
        v-if="isEmergencyGrantOnly"
        title="Notfallzugang"
        message="Rechte werden über den Identity Provider verwaltet. Eine hier vergebene Rolle ist ein Notfallzugang: Sie braucht eine Begründung und ein Ablaufdatum innerhalb der erlaubten Höchstdauer."
    />

    <UFormGroup v-if="!userId" label="Benutzer" name="user" required>
      <USelectMenu
          v-model="state.user"
          :searchable="searchUsers"
          searchable-placeholder="Name oder Benutzername"
          option-attribute="label"
          by="id"
          :debounce="300"
          placeholder="Benutzer suchen"
      />
    </UFormGroup>

    <UFormGroup label="Rolle" name="roleOptionKey" required :help="selectedGrantableRole?.role.description">
      <USelect v-model="state.roleOptionKey" :options="roleOptions" placeholder="Rolle auswählen" />
    </UFormGroup>

    <UFormGroup
        label="Gültig bis"
        name="expiresOn"
        :required="isEmergencyGrantOnly"
        :help="isEmergencyGrantOnly ? 'Die Rolle endet mit Ablauf dieses Tages.' : 'Optional. Ohne Datum gilt die Rolle, bis sie entzogen wird.'"
    >
      <UInput v-model="state.expiresOn" type="date" :min="earliestExpiryDate" />
    </UFormGroup>

    <UFormGroup
        label="Begründung"
        name="reason"
        :required="isEmergencyGrantOnly"
        :help="isEmergencyGrantOnly ? 'Wird im Verlauf gespeichert.' : 'Optional. Wird im Verlauf gespeichert.'"
    >
      <UTextarea v-model="state.reason" :maxlength="1024" :rows="2" />
    </UFormGroup>

    <div class="flex justify-end gap-2">
      <slot name="actions" />
      <UButton type="submit" label="Rolle vergeben" icon="i-heroicons-user-plus" :loading="saving" />
    </div>
  </UForm>
</template>
