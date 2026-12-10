<template>
  <div class="restocking">
    <div class="page-header">
      <h2>{{ t('restocking.title') }}</h2>
      <p>{{ t('restocking.description') }}</p>
    </div>

    <div class="card">
      <div class="budget-row">
        <label for="budget-slider" class="budget-label">{{ t('restocking.budgetLabel') }}</label>
        <span class="budget-value" aria-hidden="true">{{ formatMoney(budget) }}</span>
      </div>
      <input
        id="budget-slider"
        v-model.number="budget"
        class="budget-slider"
        type="range"
        :min="BUDGET_MIN"
        :max="BUDGET_MAX"
        :step="BUDGET_STEP"
        :aria-valuetext="formatMoney(budget)"
      />
      <div class="budget-scale">
        <span>{{ formatMoney(BUDGET_MIN) }}</span>
        <span>{{ formatMoney(BUDGET_MAX) }}</span>
      </div>
    </div>

    <div v-if="error" class="error" role="alert">{{ error }}</div>
    <div v-if="loading && !result" class="loading">{{ t('common.loading') }}</div>

    <template v-if="result">
      <div class="stats-grid">
        <div class="stat-card">
          <div class="stat-label">{{ t('restocking.budget') }}</div>
          <div class="stat-value">{{ formatMoney(result.budget) }}</div>
        </div>
        <div class="stat-card info">
          <div class="stat-label">{{ t('restocking.totalCost') }}</div>
          <div class="stat-value">{{ formatMoney(result.total_cost) }}</div>
        </div>
        <div class="stat-card success">
          <div class="stat-label">{{ t('restocking.remaining') }}</div>
          <div class="stat-value">{{ formatMoney(result.remaining_budget) }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">{{ t('restocking.coverage') }}</div>
          <div class="stat-value">{{ coveragePercent }}%</div>
          <div
            class="progress"
            role="progressbar"
            :aria-label="t('restocking.coverage')"
            aria-valuemin="0"
            aria-valuemax="100"
            :aria-valuenow="coveragePercent"
          >
            <div class="progress-fill" :style="{ width: coveragePercent + '%' }"></div>
          </div>
          <div class="coverage-detail">
            {{ t('restocking.coverageDetail', { percent: coveragePercent, full: formatMoney(result.full_restock_cost) }) }}
          </div>
        </div>
      </div>

      <div class="card" :class="{ stale: loading }">
        <div class="card-header">
          <h3 class="card-title">{{ t('restocking.recommendations') }} ({{ result.items.length }})</h3>
          <button
            type="button"
            class="place-order"
            :disabled="!canPlaceOrder"
            @click="placeOrder"
          >
            {{ submitting ? t('restocking.placing') : t('restocking.placeOrder') }}
          </button>
        </div>

        <div v-if="orderError" class="error" role="alert">{{ orderError }}</div>
        <div v-if="confirmation" class="success-banner" role="status">
          {{ t('restocking.orderSuccess', { orderNumber: confirmation.order_number, date: formatDate(confirmation.expected_delivery) }) }}
          <router-link to="/orders">{{ t('restocking.viewOrders') }}</router-link>
        </div>

        <div v-if="result.items.length === 0" class="empty-state">{{ t('restocking.empty') }}</div>
        <div v-else class="table-container">
          <table>
            <thead>
              <tr>
                <th>{{ t('restocking.table.item') }}</th>
                <th>{{ t('restocking.table.sku') }}</th>
                <th>{{ t('restocking.table.trend') }}</th>
                <th class="num">{{ t('restocking.table.quantity') }}</th>
                <th class="num">{{ t('restocking.table.unitCost') }}</th>
                <th class="num">{{ t('restocking.table.lineTotal') }}</th>
                <th class="num">{{ t('restocking.table.leadTime') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in result.items" :key="item.sku">
                <td>
                  <strong>{{ translateProductName(item.name) }}</strong>
                  <span v-if="item.partial" class="badge warning partial-badge">{{ t('restocking.partial') }}</span>
                </td>
                <td>{{ item.sku }}</td>
                <td>
                  <span :class="['badge', item.trend]">{{ trendLabel(item.trend) }}</span>
                </td>
                <td class="num">{{ item.quantity }}</td>
                <td class="num">{{ formatMoney(item.unit_cost, 2) }}</td>
                <td class="num"><strong>{{ formatMoney(item.line_total, 2) }}</strong></td>
                <td class="num">{{ t('restocking.leadTimeDays', { days: item.lead_time_days }) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>
  </div>
</template>

<script>
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { api } from '../api'
import { useI18n } from '../composables/useI18n'
import { formatCurrencyWithDecimals } from '../utils/currency'

const BUDGET_MIN = 0
const BUDGET_MAX = 5000
const BUDGET_STEP = 50
const DEBOUNCE_MS = 250

export default {
  name: 'Restocking',
  setup() {
    const { t, currentCurrency, currentLocale, translateProductName } = useI18n()

    const budget = ref(1000)
    const result = ref(null)
    const loading = ref(false)
    const error = ref(null)
    const submitting = ref(false)
    const orderError = ref(null)
    const confirmation = ref(null)

    let debounceTimer = null
    // Monotonic id so only the latest request may update state (guards against out-of-order responses)
    let requestSeq = 0

    const formatMoney = (amount, decimals = 0) =>
      formatCurrencyWithDecimals(Number(amount) || 0, currentCurrency.value, decimals)

    const formatDate = (value) => {
      const date = new Date(value)
      if (isNaN(date.getTime())) return '-'
      return date.toLocaleDateString(currentLocale.value === 'ja' ? 'ja-JP' : 'en-US', {
        year: 'numeric',
        month: 'short',
        day: 'numeric'
      })
    }

    const trendLabel = (trend) => {
      const key = `trends.${trend}`
      const label = t(key)
      // t() returns the key when missing; fall back to the raw value
      return label === key ? trend : label
    }

    // Share of the full restock cost covered by this budget, clamped to 0-100
    const coveragePercent = computed(() => {
      if (!result.value || !result.value.full_restock_cost) return 0
      const pct = (result.value.total_cost / result.value.full_restock_cost) * 100
      return Math.min(100, Math.max(0, Math.round(pct)))
    })

    const canPlaceOrder = computed(
      // Also block while a refetch is pending so the order always matches what is shown
      () => !!result.value && result.value.items.length > 0 && !submitting.value && !loading.value
    )

    const loadRecommendations = async () => {
      const seq = ++requestSeq
      loading.value = true
      error.value = null
      try {
        const data = await api.getRestockingRecommendations(budget.value)
        if (seq !== requestSeq) return // stale response
        result.value = data
      } catch (err) {
        if (seq !== requestSeq) return
        error.value = t('restocking.loadError')
        console.error('Restocking load error:', err)
      } finally {
        if (seq === requestSeq) loading.value = false
      }
    }

    // Debounce so dragging the slider does not fire a request per step
    watch(budget, () => {
      confirmation.value = null
      orderError.value = null
      // Mark loading immediately so the order button is disabled while the debounce is pending
      loading.value = true
      clearTimeout(debounceTimer)
      debounceTimer = setTimeout(loadRecommendations, DEBOUNCE_MS)
    })

    const placeOrder = async () => {
      if (!canPlaceOrder.value) return
      submitting.value = true
      orderError.value = null
      confirmation.value = null
      try {
        // Use the budget the displayed recommendations were computed for
        confirmation.value = await api.createRestockingOrder(
          result.value.budget,
          result.value.items.map(({ sku, quantity }) => ({ sku, quantity }))
        )
      } catch (err) {
        orderError.value = err.response?.data?.detail || t('restocking.orderError')
        console.error('Place order error:', err)
      } finally {
        submitting.value = false
      }
    }

    onMounted(loadRecommendations)
    onBeforeUnmount(() => {
      clearTimeout(debounceTimer)
      requestSeq++ // drop any in-flight response
    })

    return {
      t,
      BUDGET_MIN,
      BUDGET_MAX,
      BUDGET_STEP,
      budget,
      result,
      loading,
      error,
      submitting,
      orderError,
      confirmation,
      coveragePercent,
      canPlaceOrder,
      formatMoney,
      formatDate,
      trendLabel,
      placeOrder,
      translateProductName
    }
  }
}
</script>

<style scoped>
.budget-row {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  margin-bottom: 0.75rem;
}

.budget-label {
  font-weight: 600;
  color: #0f172a;
}

.budget-value {
  font-size: 1.5rem;
  font-weight: 700;
  color: #0f172a;
}

.budget-slider {
  width: 100%;
  accent-color: #2563eb;
}

.budget-scale {
  display: flex;
  justify-content: space-between;
  font-size: 0.813rem;
  color: #64748b;
  margin-top: 0.25rem;
}

.progress {
  height: 8px;
  background: #e2e8f0;
  border-radius: 4px;
  overflow: hidden;
  margin-top: 0.625rem;
}

.progress-fill {
  height: 100%;
  background: #2563eb;
  transition: width 0.2s ease;
}

.coverage-detail {
  margin-top: 0.375rem;
  font-size: 0.813rem;
  color: #64748b;
}

.stale {
  opacity: 0.6;
  transition: opacity 0.15s ease;
}

.num {
  text-align: right;
}

.partial-badge {
  margin-left: 0.5rem;
}

.place-order {
  background: #0f172a;
  color: white;
  border: none;
  border-radius: 6px;
  padding: 0.5rem 1.25rem;
  font-weight: 600;
  font-size: 0.875rem;
  cursor: pointer;
}

.place-order:hover:not(:disabled) {
  background: #1e293b;
}

.place-order:disabled {
  background: #cbd5e1;
  cursor: not-allowed;
}

.success-banner {
  background: #ecfdf5;
  border: 1px solid #a7f3d0;
  color: #065f46;
  padding: 1rem;
  border-radius: 8px;
  margin: 1rem 0;
  font-size: 0.938rem;
}

.success-banner a {
  margin-left: 0.75rem;
  color: #2563eb;
  font-weight: 600;
}

.empty-state {
  text-align: center;
  padding: 2rem;
  color: #64748b;
  font-size: 0.938rem;
}
</style>
