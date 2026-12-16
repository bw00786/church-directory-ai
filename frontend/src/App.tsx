import React from 'react'
import AppBar from '@mui/material/AppBar'
import Toolbar from '@mui/material/Toolbar'
import Typography from '@mui/material/Typography'
import Box from '@mui/material/Box'
import Container from '@mui/material/Container'
import Stack from '@mui/material/Stack'
import Chip from '@mui/material/Chip'
import FiberManualRecordIcon from '@mui/icons-material/FiberManualRecord'
import ChurchIcon from '@mui/icons-material/Church'

import { AiObservation } from './components/AiObservation'
import { AIDirectorPanel } from './components/AIDirectorPanel'
import { AssistantChat } from './components/AssistantChat'
import { AtemPanel } from './components/AtemPanel'
import { CameraPanels, RigSummary } from './components/CameraPanels'
import { CameraObservation } from './components/CameraObservation'
import { CueSheet } from './components/CueSheet'
import { DetectionOverlay } from './components/DetectionOverlay'
import { EventTimeline } from './components/EventTimeline'
import { RosterPanel } from './components/RosterPanel'
import { SlidesPanel } from './components/SlidesPanel'
import { ApiKeyGate } from './components/ApiKeyGate'
import { SetupWizard, SetupWizardButton } from './components/SetupWizard'
import { RehearsalPanel } from './components/RehearsalPanel'
import { ServiceReview } from './components/ServiceReview'
import { SystemStatus } from './components/SystemStatus'
import { VisionPanel } from './components/VisionPanel'
import { VoiceAttentionPanel } from './components/VoiceAttentionPanel'
import { LivestreamAlerts } from './components/LivestreamAlerts'
import { LivestreamPanel } from './components/LivestreamPanel'
import { useHealth } from './hooks/useHealth'
import { LivestreamHealthProvider } from './hooks/useLivestreamHealth'

export function App() {
  return (
    <LivestreamHealthProvider>
      <AppLayout />
    </LivestreamHealthProvider>
  )
}

function AppLayout() {
  return (
    <Box sx={{ minHeight: '100vh', bgcolor: 'background.default' }}>
      <ApiKeyGate />
      <SetupWizard />
      <AppBar position="static" color="transparent" elevation={0} sx={{ borderBottom: 1, borderColor: 'divider' }}>
        <Toolbar sx={{ py: 1.5, gap: 2 }}>
          <ChurchIcon color="primary" fontSize="large" />
          <Box sx={{ flexGrow: 1 }}>
            <Typography variant="h6" component="h1" sx={{ lineHeight: 1.2 }}>
              Church Production Director
            </Typography>
            <Typography variant="body2" color="text.secondary">
              AI-assisted worship production control
            </Typography>
          </Box>
          <SetupWizardButton />
          <SystemChip />
        </Toolbar>
      </AppBar>
      <LivestreamAlerts />

      <Container maxWidth="xl" sx={{ py: 3 }}>
        <Stack spacing={3}>
          <Box
            sx={{
              display: 'grid',
              gap: 3,
              gridTemplateColumns: {
                xs: '1fr',
                md: 'repeat(2, 1fr)',
                lg: 'repeat(4, 1fr)',
              },
            }}
          >
            <VisionPanel />
            <CameraObservation />
            <DetectionOverlay />
            <AiObservation />
          </Box>

          <Box
            sx={{
              display: 'grid',
              gap: 3,
              alignItems: 'start',
              gridTemplateColumns: {
                xs: '1fr',
                md: '1fr 1fr',
                lg: '2fr 1fr 1fr 1fr',
              },
            }}
          >
            <CueSheet />
            <Stack spacing={3}>
              <AtemPanel />
              <LivestreamPanel />
            </Stack>
            <CameraPanels />
            <SlidesPanel />
          </Box>

          <Box
            sx={{
              display: 'grid',
              gap: 3,
              alignItems: 'start',
              gridTemplateColumns: { xs: '1fr', lg: '2fr 1fr' },
            }}
          >
            <VoiceAttentionPanel />
            <Stack spacing={3}>
              <Box id="system-status" sx={{ scrollMarginTop: 24 }}>
                <SystemStatus />
              </Box>
              <RigSummary />
            </Stack>
          </Box>

          <Box id="ai-director-panel" tabIndex={-1} sx={{ scrollMarginTop: 24 }}>
            <AIDirectorPanel />
          </Box>

          <Box
            sx={{
              display: 'grid',
              gap: 3,
              alignItems: 'start',
              gridTemplateColumns: { xs: '1fr', lg: '1fr 2fr' },
            }}
          >
            <RehearsalPanel />
            <ServiceReview />
          </Box>

          <RosterPanel />

          <Box id="assistant-confirmation" tabIndex={-1} sx={{ scrollMarginTop: 24 }}>
            <AssistantChat />
          </Box>

          <EventTimeline />
        </Stack>
      </Container>
    </Box>
  )
}

/** Live readiness chip: ready / degraded / not ready / offline from GET /health/ready. */
function SystemChip() {
  const { ready, backendDown } = useHealth()
  const status = backendDown ? 'offline' : ready?.status ?? 'checking'
  const color = status === 'ready' ? 'success' : status === 'degraded' ? 'warning' : status === 'checking' ? 'default' : 'error'
  const label = status === 'ready' ? 'System Ready' : status === 'degraded' ? 'Degraded' : status === 'not_ready' ? 'Not Ready' : status === 'offline' ? 'Backend Offline' : 'Checking…'
  const down = ready ? Object.entries(ready.components).filter(([, c]) => c.status === 'down' || c.status === 'degraded').map(([k, c]) => `${k}: ${c.detail}`) : []
  return (
    <Chip
      icon={<FiberManualRecordIcon sx={{ fontSize: 12 }} />}
      label={label}
      color={color}
      variant="outlined"
      size="small"
      title={down.join('\n') || undefined}
      component="a"
      href="#system-status"
      clickable
    />
  )
}

export default App
