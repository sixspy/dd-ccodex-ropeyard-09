const ViewDashboard = {
  props: ["msg"],
  emits: ["msg"],
  data() {
    return { data: null };
  },
  async mounted() {
    try {
      const r = await RopeApi.dashboard();
      this.data = r.data;
    } catch (e) {
      this.$emit("msg", e.message);
    }
  },
  template: `
  <div>
    <div class="panel" v-if="data">
      <h2>总览</h2>
      <p style="color:#9aadc2;white-space:pre-wrap">{{ data.blurb }}</p>
      <div class="grid" style="margin-top:12px">
        <div class="stat"><div class="k">纱锭批</div><div class="v">{{ data.lots }}</div></div>
        <div class="stat"><div class="k">已锁定批</div><div class="v">{{ data.locked_lots }}</div></div>
        <div class="stat"><div class="k">运转机次</div><div class="v">{{ data.open_runs }}</div></div>
        <div class="stat"><div class="k">已结批</div><div class="v">{{ data.closed_runs }}</div></div>
        <div class="stat"><div class="k">正式检定</div><div class="v">{{ data.formal_proofs }}</div></div>
        <div class="stat"><div class="k">影子检定</div><div class="v">{{ data.shadow_proofs }}</div></div>
        <div class="stat"><div class="k">正式发运</div><div class="v">{{ data.formal_cuts }}</div></div>
        <div class="stat"><div class="k">卷盘余长米</div><div class="v">{{ data.reel_residual_m }}</div></div>
      </div>
    </div>
    <div class="panel" v-if="data">
      <h2>结批双写对账</h2>
      <p v-if="data.close_edge_alarm_count === 0" style="color:#7ee787;font-weight:600">
        ✓ 全部已结批机次的主档与卷盘边同事务齐套，无缺边
      </p>
      <table v-else>
        <thead><tr><th>机次</th><th>应落边</th><th>实落边</th><th>缺边纱锭ID</th><th>判定</th></tr></thead>
        <tbody>
          <tr v-for="a in data.close_edge_alarms" :key="a.run_id" style="color:#ff7b72">
            <td>{{ a.run_code }}</td><td>{{ a.expected }}</td><td>{{ a.actual }}</td>
            <td>{{ a.missing.join(', ') || '全缺' }}</td><td>✗ 缺边假绿拦截</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel" v-if="data">
      <h2>手册要点</h2>
      <table>
        <thead><tr><th>条目</th><th>说明</th></tr></thead>
        <tbody>
          <tr v-for="h in data.handbook" :key="h.title"><td>{{ h.title }}</td><td>{{ h.body }}</td></tr>
        </tbody>
      </table>
    </div>
  </div>`,
};
