// 直接使用宿主提供的 Vue 与 Ant Design 运行时，面板随插件一起打包。
globalThis.__AUTO_MAS_PLUGIN_MODULE__ = (() => {
  const { vue, antd, host } = globalThis.__AUTO_MAS_HOST__
  const { h, shallowRef, onUnmounted } = vue
  const { Alert, Progress, Space, Table, Tag } = antd

  function versions(t, update) {
    const values = ['currentVersion', 'latestVersion', 'requiredAutoMas', 'preparedVersion']
    return h(Space, { wrap: true, size: 22 }, () =>
      values.filter(key => update[key]).map(key =>
        h('span', [t(key === 'currentVersion' ? 'installedVersion' : key), ' ', update[key]])
      )
    )
  }

  function components(t, rows) {
    return h(Table, {
      size: 'small',
      rowKey: 'id',
      pagination: false,
      dataSource: rows,
      columns: [
        { title: t('component'), dataIndex: 'name' },
        { title: t('version'), dataIndex: 'version' },
        {
          title: t('status'),
          dataIndex: 'installed',
          customRender: ({ text }) =>
            h(Tag, { color: text ? 'green' : 'orange' }, () => t(text ? 'ready' : 'missing')),
        },
      ],
    })
  }

  return {
    name: 'ModAvdMaintenance',
    props: { panel: { type: Object, required: true } },
    setup(props) {
      const panel = host.usePanel(props.panel)
      const t = key => panel.t('panel.' + key)
      const snapshot = shallowRef({})
      const progress = shallowRef()
      let seq = -1
      const off = panel.onEvent('update.progress', data => {
        if (data.seq <= seq) return
        seq = data.seq
        progress.value = data
      })
      const read = () => {
        const data = panel.values.value.ui.maintenance ?? {}
        if ((data.seq ?? 0) < (snapshot.value.seq ?? 0)) return
        snapshot.value = data
        if ((data.seq ?? 0) < seq) return
        seq = data.seq ?? 0
        progress.value = data.progress ?? data.update?.progress
      }
      const offRead = panel.onConfigReloaded(read)
      onUnmounted(() => { off(); offRead() })
      read()

      return () => {
        const { update, components: checks } = snapshot.value
        const current = progress.value
        const warning = update?.checkError || update?.notUpdatableReason
        const rows = []
        if (update) rows.push(versions(t, update))
        if (warning) rows.push(h(Alert, { type: 'warning', message: warning, showIcon: true }))
        if (current?.message) {
          rows.push(current.status === 'failed'
            ? h(Alert, { type: 'error', message: current.message, showIcon: true })
            : h('span', current.message))
        }
        if (Number.isFinite(current?.percent)) {
          rows.push(h(Progress, {
            percent: Math.round(current.percent),
            status: current.status === 'failed' ? 'exception' : current.status === 'running' ? 'active' : 'success',
          }))
        }
        if (checks?.components?.length) rows.push(components(t, checks.components))
        for (const item of checks?.items ?? []) {
          rows.push(h(Alert, {
            key: item.id,
            type: item.ok ? 'success' : item.blocking === false ? 'warning' : 'error',
            message: item.title,
            description: [item.reason, item.advice].filter(Boolean).join(' '),
            showIcon: true,
          }))
        }
        return rows.length ? h(Space, { direction: 'vertical', size: 12, style: { width: '100%' } }, () => rows) : null
      }
    },
  }
})()
