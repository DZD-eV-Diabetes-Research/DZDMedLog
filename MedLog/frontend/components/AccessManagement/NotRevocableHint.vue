<script setup lang="ts">
import type { SchemaDenialReason } from "#open-fetch-schemas/medlogapi";
import { notRevocableReasonLabels } from "~/constants";

const props = defineProps<{
  reason?: SchemaDenialReason | null;
}>();

const text = computed(() => {
  return (props.reason && notRevocableReasonLabels[props.reason]) || "Diese Rolle kann hier nicht entzogen werden.";
});
</script>

<template>
  <UTooltip :text="text" :popper="{ arrow: true }" :ui="{ width: 'max-w-md' }">
    <UIcon name="i-heroicons-lock-closed-solid" class="text-slate-500" :aria-label="text" />
  </UTooltip>
</template>
