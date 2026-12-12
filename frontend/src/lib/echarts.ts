import { init, use } from 'echarts/core'
import { BarChart, CandlestickChart, CustomChart, HeatmapChart, LineChart, PieChart } from 'echarts/charts'
import {
  AxisPointerComponent, DataZoomComponent, GraphicComponent, GridComponent, LegendComponent,
  MarkAreaComponent, MarkLineComponent, MarkPointComponent, TitleComponent, TooltipComponent, VisualMapComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

use([
  BarChart, CandlestickChart, CustomChart, HeatmapChart, LineChart, PieChart,
  AxisPointerComponent, CanvasRenderer, DataZoomComponent, GraphicComponent, GridComponent, LegendComponent,
  MarkAreaComponent, MarkLineComponent, MarkPointComponent, TitleComponent, TooltipComponent, VisualMapComponent,
])

export { connect, getInstanceByDom, init } from 'echarts/core'
export type ECharts = ReturnType<typeof init>
export type { EChartsOption, LineSeriesOption, BarSeriesOption, SeriesOption, YAXisComponentOption } from 'echarts'
