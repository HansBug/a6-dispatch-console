import { defineAsyncComponent, defineComponent, h, type Component } from 'vue'
import Drawer from 'primevue/drawer'
import LoadState from './components/LoadState.vue'
import ReadFailure from './components/ReadFailure.vue'

export function lazyView<T extends Component>(
  loader: () => Promise<{ default: T }>,
  title: string | (() => string),
  drawer = false,
) {
  function state(failed = false) {
    return defineComponent({
      inheritAttrs: false,
      emits: ['close'],
      setup(_, { emit }) {
        return () => {
          const name = typeof title === 'string' ? title : title()
          const render = () =>
            failed
              ? h(ReadFailure, {
                  label: name + '界面未能载入',
                  note: '重新加载会返回当前页面。',
                  onRetry: () => window.location.reload(),
                })
              : h(LoadState, { label: drawer ? '正在打开' + name : '正在加载' + name + '界面' })
          if (!drawer) return render()
          return h(
            Drawer,
            {
              visible: true,
              position: 'right',
              header: name,
              class: 'pending-drawer',
              'onUpdate:visible': (open: boolean) => {
                if (!open) emit('close')
              },
            },
            { default: render },
          )
        }
      },
    })
  }
  return defineAsyncComponent<T>({
    loader,
    delay: 0,
    loadingComponent: state(),
    errorComponent: state(true),
    timeout: 60000,
  })
}
