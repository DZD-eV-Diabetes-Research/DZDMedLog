<script setup lang="ts">
defineProps<{
  holderLabel: string;
  roleLabel: string;
}>();

const modelValue = defineModel<boolean>();

const emit = defineEmits<{
  cancel: [];
  confirm: [reason: string];
}>();

const reason = ref('');

watch(modelValue, (isOpen) => {
  if (isOpen) {
    reason.value = '';
  }
});
</script>

<template>
  <ConfirmationModal
      v-model="modelValue"
      title="Rolle entziehen"
      :is-dangerous-to-confirm="true"
      confirm-label="Entziehen"
      @cancel="emit('cancel')"
      @confirm="emit('confirm', reason.trim())"
  >
    <template #description>
      <p class="break-words">
        Möchten Sie
        <span class="font-semibold">{{ holderLabel }}</span>
        die Rolle
        <span class="font-semibold">{{ roleLabel }}</span>
        wirklich entziehen?
      </p>
      <UFormGroup label="Begründung" help="Optional. Wird im Verlauf gespeichert." class="mt-4">
        <UTextarea v-model="reason" :maxlength="1024" :rows="2" />
      </UFormGroup>
    </template>
  </ConfirmationModal>
</template>
