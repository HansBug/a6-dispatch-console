import { createApp } from 'vue'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import PrimeVue from 'primevue/config'
import Aura from '@primeuix/themes/aura'
import { definePreset } from '@primeuix/themes'
import 'element-plus/theme-chalk/base.css'
import 'element-plus/es/components/button/style/css'
import 'element-plus/es/components/tag/style/css'
import 'element-plus/es/components/input/style/css'
import 'element-plus/es/components/select/style/css'
import 'element-plus/es/components/segmented/style/css'
import 'element-plus/es/components/pagination/style/css'
import 'element-plus/es/components/drawer/style/css'
import './style.css'
import './workspace.css'
import SessionBoundary from './SessionBoundary.vue'
const OperationsAura=definePreset(Aura,{
  semantic:{
    primary:{50:'#f3f1fe',100:'#e9e5fd',200:'#d8d1fa',300:'#b9adf5',400:'#9989ec',500:'#7865d9',600:'#6652c4',700:'#5744a5',800:'#483889',900:'#3c316f',950:'#272147'},
    colorScheme:{ light:{primary:{color:'{primary.600}',inverseColor:'#fff',hoverColor:'{primary.700}',activeColor:'{primary.800}'}}},
  },
})
const queryClient = new QueryClient({defaultOptions: {queries: {retry: false, refetchOnWindowFocus: false}}})
createApp(SessionBoundary).use(VueQueryPlugin, {queryClient}).use(PrimeVue,{theme:{preset:OperationsAura,options:{darkModeSelector:false}},ripple:false}).mount('#app')
