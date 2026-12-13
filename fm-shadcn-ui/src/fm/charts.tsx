import { Area, AreaChart, Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'

const tip = { borderRadius: 10, fontSize: 12, border: '1px solid var(--border)', background: 'var(--popover)', color: 'var(--popover-foreground)' } as const

export function MsgTrendChart({ daily }: { daily: any[] }) {
  return (
    <ResponsiveContainer width='100%' height='100%'>
      <AreaChart data={daily} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
        <defs>
          <linearGradient id='fmMsgFill' x1='0' y1='0' x2='0' y2='1'>
            <stop offset='0%' stopColor='var(--chart-1)' stopOpacity={0.16} />
            <stop offset='55%' stopColor='var(--chart-1)' stopOpacity={0.06} />
            <stop offset='100%' stopColor='var(--chart-1)' stopOpacity={0} />
          </linearGradient>
        </defs>
        <CartesianGrid vertical={false} stroke='var(--border)' strokeOpacity={0.45} />
        <XAxis dataKey='day' tickLine={false} axisLine={false} fontSize={13} tickMargin={8} className='fill-muted-foreground' />
        <YAxis tickLine={false} axisLine={false} fontSize={13} width={44} className='fill-muted-foreground' />
        <Tooltip contentStyle={tip} />
        <Area type='monotone' dataKey='total' name='消息数' stroke='var(--chart-1)' strokeWidth={2.25} fill='url(#fmMsgFill)' dot={false} activeDot={{ r: 4, strokeWidth: 2, stroke: 'var(--background)' }} />
      </AreaChart>
    </ResponsiveContainer>
  )
}

export function RespHistChart({ hist }: { hist: any[] }) {
  return (
    <ResponsiveContainer width='100%' height='100%'>
      <BarChart data={hist} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
        <CartesianGrid vertical={false} stroke='var(--border)' strokeOpacity={0.45} />
        <XAxis dataKey='bucket' tickLine={false} axisLine={false} fontSize={12} tickMargin={8} className='fill-muted-foreground' />
        <YAxis tickLine={false} axisLine={false} fontSize={12} width={40} className='fill-muted-foreground' />
        <Tooltip contentStyle={tip} />
        <Bar dataKey='count' name='次数' fill='var(--chart-1)' fillOpacity={0.78} radius={[5, 5, 0, 0]} maxBarSize={36} />
      </BarChart>
    </ResponsiveContainer>
  )
}

export function HoursChart({ hours }: { hours: any[] }) {
  return (
    <ResponsiveContainer width='100%' height='100%'>
      <BarChart data={hours} margin={{ top: 6, right: 8, left: -18, bottom: 0 }}>
        <CartesianGrid strokeDasharray='3 3' vertical={false} className='stroke-border' />
        <XAxis dataKey='hour' tickLine={false} axisLine={false} fontSize={11} className='fill-muted-foreground' />
        <YAxis tickLine={false} axisLine={false} fontSize={11} className='fill-muted-foreground' />
        <Tooltip contentStyle={{ borderRadius: 8, fontSize: 12 }} />
        <Bar dataKey='count' name='消息数' fill='var(--chart-1)' fillOpacity={0.78} radius={[4, 4, 0, 0]} maxBarSize={20} />
      </BarChart>
    </ResponsiveContainer>
  )
}
