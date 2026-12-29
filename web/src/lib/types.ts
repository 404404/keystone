// Shapes returned by /api/status, /api/events and /api/activity.
// Every field is optional: the dashboard must render against older runtimes,
// partially-initialised subsystems and sanitized demo payloads alike.

export type Dict = Record<string, unknown>

export interface ProtectAiSettings {
  ram?: boolean
  stt?: boolean
  faceRecognition?: boolean
  lpr?: boolean
  faceEnhance?: boolean
  aiSummary?: boolean
}

export interface ControlStatus {
  enabled?: boolean
  adopted?: boolean
  connected?: boolean
  connections?: number
  lastError?: string | null
  consoleName?: string
  protectVersion?: string
  protectAiSettings?: ProtectAiSettings
  protectFaceRecognitionUpdatedAtMs?: number | null
  commands?: Record<string, number>
}

export interface SearchStatus {
  connected?: boolean
  lastError?: string | null
  queriesServed?: number
  imageQueriesServed?: number
}

export interface SearchDbStatus {
  monitored?: boolean
  state?: "not_monitored" | "waiting" | "connected" | "unreachable" | "not_saving" | "query_failed"
  message?: string
  lastSessionSecondsAgo?: number | null
  lastWriteSecondsAgo?: number | null
}

export interface WorkerStatus {
  queued?: number
  active?: number
  liveQueued?: number
  liveActive?: number
  completed?: number
  failed?: number
  /** Caption jobs failed in a row since the last caption success (absent on older runtimes). */
  captionConsecutiveFailed?: number
  captionLastError?: string | null
  captionLastErrorAt?: number | null
  captionLastSuccessAt?: number | null
  avgLatencyMs?: number
  lastLatencyMs?: number
  retroactiveQueued?: number
  retroactiveActive?: number
  retroactiveCompleted?: number
  retroactiveFailed?: number
  retroactiveImagesIndexed?: number
  enhanceCompleted?: number
  [key: string]: unknown
}

export interface VisionStatus {
  ready?: boolean
  lastError?: string | null
  provider?: string
  model?: string
  baseUrl?: string
  maxFrames?: number
  frameLayout?: string
  layout?: string
  protectAiSummary?: boolean
  /** vision.provider openvino: the built-in caption model. */
  local?: VisionLocalStatus
}

export interface VisionLocalStatus {
  model?: string
  label?: string
  state?: string // idle | downloading | loading | ready | failed
  device?: string | null
  requestedDevice?: string
  fallbackReason?: string | null
  lastError?: string | null
  loadSeconds?: number | null
  sizeBytes?: number
  downloadedBytes?: number
  repo?: string
  revision?: string
}

export interface EmbeddingsStatus {
  enabled?: boolean
  backend?: string
  provider?: string
  device?: string
  openvinoDevice?: string
  quantization?: string
  textModelLoaded?: boolean
  retroactiveProcessing?: boolean
  [key: string]: unknown
}

export interface AccelerationFallback {
  requestedProvider: string
  reason: string
}

export interface AccelerationStatus {
  enabled?: boolean
  label?: string
  active?: string
  backend?: string
  provider?: string
  executionProvider?: string
  device?: string
  openvinoDevice?: string
  openvinoDevices?: { id: string; name: string }[]
  openvino?: boolean
  cudaAvailable?: boolean
  ffmpegHwaccel?: string
  hardware?: {
    renderNodes: {
      path: string
      accessible: boolean
      gid: number
      vendor: string | null
      vendorId: string | null
      deviceId: string | null
    }[]
    gpuDeviceFiles: string[]
    videoDecode: { ready: boolean; backend: "vaapi" | "videotoolbox" | "software"; device: string | null }
  }
  fallbacks?: Record<string, AccelerationFallback>
  diagnostics?: string[]
  precision?: string
  coremlAvailable?: boolean
  coremlComputeUnits?: string
  coremlModelFormat?: string
  coremlCacheDir?: string
  activeProviders?: Record<string, string>
  gpuWatchdog?: {
    restartOnLoss?: boolean
    suspended?: boolean
    suspendedAfterRestarts?: number
    recentRestarts?: number
    maxRestarts?: number
    windowMinutes?: number
    lossDetectedAt?: number | null
    lossModel?: string | null
    lossError?: string | null
  }
  [key: string]: unknown
}

export interface FacesStatus {
  enabled?: boolean
  ready?: boolean
  detector?: string
  recognizer?: string
  nativeProtect?: boolean
  eventsScanned?: number
  facesMatched?: number
  rejectedReasons?: Record<string, number>
  lastError?: string | null
  gallery?: { people?: number; templates?: number; perPerson?: Record<string, number> }
}

export interface LprStatus {
  enabled?: boolean
  ready?: boolean
  state?: string
  nativeProtect?: boolean
  detectorProvider?: string
  ocrProvider?: string
  framesScanned?: number
  platesDetected?: number
  detector?: string
  ocr?: string
  platesRecognized?: number
  eventsAnalyzed?: number
  aiKeyPlates?: number
  aiKeyUploads?: number
  lastInferMs?: number
  lastError?: string | null
}

export interface SttStatus {
  enabled?: boolean
  ready?: boolean
  protectEnabled?: boolean
  model?: string
  quantization?: string
  completed?: number
  transcriptions?: number
  segments?: number
  avgElapsedMs?: number
  lastElapsedMs?: number
  lastError?: string | null
}

export interface EnhanceStatus {
  enabled?: boolean
  backend?: string
  model?: string
  modelLoaded?: boolean
  enhanced?: number
  lastElapsedMs?: number
  lastError?: string | null
}

export interface DetectorInfo {
  enabled?: boolean
  ready?: boolean
  model?: string
  state?: string
  provider?: string
  scansRun?: number
  scanIntervalSeconds?: number
  inferenceCount?: number
  inferenceFailures?: number
  lastInferMs?: number | null
  detections?: number
  eventsEmitted?: number
  totalPackages?: number
  quantization?: string
  lastError?: string | null
  [key: string]: unknown
}

export interface ChannelInfo {
  streamName?: string
  connected?: boolean
  bytesSent?: number
}

export interface PairedCamera {
  deviceId?: string
  name?: string
  width?: number
  height?: number
  fps?: number
  relayRunning?: boolean
  avcIncompatible?: boolean
  relayError?: string | null
  bytesSent?: number
  channels?: Record<string, ChannelInfo>
  enabledTypes?: string[]
  licensePlateEnabled?: boolean
  packageEnabled?: boolean
  packageEnabledOverride?: boolean | null
  lprProvider?: string
  lprProviderOverride?: string | null
  friendlyName?: string | null
  audioSpeakEnabled?: boolean
  audioVadRunning?: boolean
  audioTypes?: string[]
  enabledAudioTypes?: string[]
  smartDetectAudioTypes?: string[]
  framesAnalyzed?: number
  /** Total sampled frames skipped to stay live since pairing. */
  framesDropped?: number
  analyzerStalled?: boolean
  /** Longest time a frame waited to be decoded in the last five minutes. */
  analyzerLagMs?: number
  /** Sampled frames skipped to stay live in the last five minutes. */
  analyzerDroppedRecent?: number
  eventsEmitted?: number
  audioEventsEmitted?: number
  facesDetected?: number
  platesRecognized?: number
  packagesDetected?: number
  vaapiActive?: boolean
  hwaccelBackend?: "vaapi" | "videotoolbox" | null
  profileDiscovery?: OnvifProfileDiscovery
  analysisStream?: AnalysisStreamStatus
  protectOverlay?: { enabled: boolean; running: boolean; width?: number | null; height?: number | null; fps?: number | null; encoder?: string | null; restarts?: number; fallbackReason?: string | null }
  livePreview?: { viewers: number; available?: boolean; decoderRunning?: boolean; actualFps?: number | null; lastError?: string | null; resourcesReleased?: boolean }
  hdSnapshots?: { enabled?: boolean; requests?: number; matched_estimated?: number; matched_requests?: number; fallback?: number; last_decode_ms?: number; last_estimated_error_ms?: number; backgroundTasks?: number; cacheBytes?: number; matchRate?: number }
}

export interface OnvifVideoParameters {
  codec?: string | null
  encoding?: string | null
  width?: number | null
  height?: number | null
  fps?: number | null
  bitrateKbps?: number | null
  sampleSeconds?: number | null
  sampleAspectRatio?: string | null
  displayAspectRatio?: string | null
  observedAt?: string | null
  source?: string
  audio?: boolean
}

export interface OnvifProfileOption {
  name: string
  token: string
  discovered?: boolean
  matchesPairedStream?: boolean
  sourceMatched?: boolean
  playable?: boolean
  status?: "discovered" | "not_observed" | "incompatible" | "source_matched" | "playable" | "failed"
  viewCompatible?: boolean | null
  eligibilityReason?: string | null
  selected?: boolean
  active?: boolean
  playback?: {
    status?: string
    transport?: string
    probeStage?: string
    probeComplete?: boolean
    probeAttemptedAt?: string
    probeAttempts?: number
    probeExitCode?: number | null
    probeElapsedMs?: number | null
    cachedEvidenceStale?: boolean
    cachedObservedAt?: string | null
    rtspNegotiated?: boolean | null
    mediaPackets?: number | null
    keyFrameObserved?: boolean | null
    decodedFrames?: number | null
    verification?: string
    reason?: string
  } | null
  encoding?: string
  width?: number
  height?: number
  fps?: number | null
  bitrateKbps?: number | null
  audio?: boolean
  observed?: OnvifVideoParameters | null
}

export interface AnalysisStreamStatus {
  configuredAdvancedFeatures?: Partial<Record<"hdSnapshotsEnabled" | "protectOverlayEnabled" | "plateOsdEnabled", boolean | null>>
  plateOsd?: {
    enabled: boolean; provider: string; mode?: string; regions?: number; shadow?: boolean
    binaryAvailable?: boolean; languagesAvailable?: boolean | null; state?: string; stats?: Record<string, number>
    p50Ms?: number | null; p95Ms?: number | null; p99Ms?: number | null
  }
  schemaVersion?: number
  deviceId?: string
  pairingGeneration?: number
  counterEpoch?: string
  analysisGeneration?: number
  readerAnalysisGeneration?: number | null
  mode?: "follow_protect" | "profile"
  activeAnalysisStream?: "protect_paired" | "onvif_profile" | null
  selectedAnalysisProfile?: string | null
  activeAnalysisProfile?: string | null
  selectedProfileToken?: string | null
  activeProfileToken?: string | null
  status?: string
  statusReason?: string | null
  failure?: string | null
  switchFailure?: string | null
  readerRunning?: boolean
  readerProcessAlive?: boolean
  readerTaskRunning?: boolean
  readerPid?: number | null
  readerGeneration?: number
  readerStartedAt?: string | null
  readerLastExitAt?: string | null
  readerLastExitCode?: number | null
  readerLastExitSource?: string | null
  readerLastExitInitiator?: string | null
  readerLastExitSignal?: number | null
  readerLastCleanupRequested?: boolean | null
  readerLastCleanupDurationMs?: number | null
  readerLastReconnectDurationMs?: number | null
  readerLastReconnectAt?: string | null
  readerRecoveryWaitSeconds?: number | null
  readerLastRunSeconds?: number | null
  readerLastRunFrames?: number | null
  readerLastFailure?: string | null
  readerFirstFrameLatencyMs?: number | null
  readerLastFrameAgeSeconds?: number | null
  readerCurrentGenerationFrameCount?: number
  readerCurrentGenerationFps?: number | null
  readerOutputFrameAt?: string | null
  readerOutputFrameAgeSeconds?: number | null
  readerOutputCondition?: string | null
  readerLoopStage?: string | null
  readerLoopStageAgeSeconds?: number | null
  readerActiveOperation?: string | null
  readerProcessingDurationMs?: number | null
  readerStdoutChunkAgeSeconds?: number | null
  readerStdoutChunkAt?: string | null
  readerStdoutReadWaitSeconds?: number | null
  readerStdoutLastReadWaitMs?: number | null
  readerStdoutLastChunkBytes?: number | null
  readerStdoutChunkCount?: number
  readerStdoutBytesSinceFrame?: number
  readerPendingOutputBytes?: number
  readerInputMode?: string | null
  readerInputPacketVisibility?: string | null
  readerSourceVideoTagAgeSeconds?: number | null
  readerRelayQueueDepth?: number | null
  readerRelayQueueBytes?: number | null
  readerRelayQueueCapacity?: number | null
  readerRestarts?: number
  analysisInputRelayRestarts?: number
  protectRelayRestarts?: number
  readerQueueOverflows?: number
  readerRelayRunning?: boolean
  fallbackCount?: number
  lastSwitch?: string | null
  protectDeclared?: OnvifVideoParameters
  observedPairedStream?: OnvifVideoParameters | null
  observedSource?: string | null
  activeReaderObserved?: (OnvifVideoParameters & {
    observedAt?: string
    readerGeneration?: number
    analysisGeneration?: number
    profileMatched?: boolean | null
    fpsSource?: string
  }) | null
  probeObserved?: (OnvifVideoParameters & { observedAt?: string }) | null
  probePlayback?: OnvifProfileOption["playback"]
  probeEvidenceStale?: boolean
  profileDiscoveryStatus?: string
  profileDiscoveryTimestamp?: string | null
  availableProfiles?: Array<{
    profileId?: string | null
    name?: string
    status?: string
    discovered?: boolean
    sourceMatched?: boolean
    playable?: boolean
    viewCompatible?: boolean | null
    selected?: boolean
    active?: boolean
    declared?: OnvifVideoParameters
    observed?: OnvifVideoParameters | null
    observedAt?: string | null
    playback?: OnvifProfileOption["playback"]
  }>
  declared?: OnvifVideoParameters
  observed?: OnvifVideoParameters | null
  observedAt?: string | null
  inputResolution?: {
    width?: number | null
    height?: number | null
    sampleAspectRatio?: string | null
    displayAspectRatio?: string | null
  }
  analysisResolution?: { width?: number | null; height?: number | null }
  analysisResolutionMeasuredAt?: string | null
  analysisMaxWidth?: number | null
  configuredAnalysisFps?: number | null
  configuredInferenceMode?: "adaptive" | "fixed" | null
  effectiveInferenceMode?: "adaptive" | "fixed"
  inferenceScheduler?: {
    decisions: Record<string, number>
    work: Record<string, number>
    trackerFilters: Record<string, number> | null
    capacity: number
    active: number
    waiting: number
    peakActive: number
    waitP50Ms: number | null
    waitP95Ms: number | null
    executionP50Ms: number | null
    executionP95Ms: number | null
  }
  configuredAnalysisMaxWidth?: number | null
  configuredSnapshotMaxWidth?: number | null
  effectiveSnapshotMaxWidth?: number | null
  effectivePackageDetection?: boolean
  configuredPackageDetection?: boolean | null
  effectiveLprProvider?: string
  configuredLprProvider?: "native" | "disabled" | null
  friendlyNameOverride?: string | null
  displayName?: string
  nameSource?: string
  analysisFpsTarget?: number | null
  sourceFpsNominal?: number | null
  analysisSourceRateLimited?: boolean
  analysisFpsObserved?: number | null
  analysisFpsWindowSeconds?: number
  analysisFpsWindowSampleCount?: number
  analysisFpsWindowSpanSeconds?: number
  analysisConsumerFpsObserved?: number | null
  analysisConsumerFpsWindowSeconds?: number
  analysisConsumerFpsWindowSampleCount?: number
  analysisConsumerFpsWindowSpanSeconds?: number
  analysisConsumerProcessingLastMs?: number | null
  analysisConsumerQueueWaitP50Ms?: number | null
  analysisConsumerQueueWaitP95Ms?: number | null
  analysisConsumerProcessingP50Ms?: number | null
  analysisConsumerProcessingP95Ms?: number | null
  analysisFramesReceived?: number
  analysisFramesQueued?: number
  analysisFramesDequeued?: number
  analysisFramesInFlight?: number
  analysisFramesCompleted?: number
  analysisFramesDropped?: number
  analysisFramesDroppedByReason?: Record<string, number>
  analysisQueueDepth?: number
  analysisFpsDegradedThreshold?: number
  analysisFrameStaleThresholdSeconds?: number
  inferenceFpsObserved?: number | null
  inferenceCount?: number
  inferenceFailures?: number
  inferenceLastMs?: number | null
  inferenceP50Ms?: number | null
  inferenceP95Ms?: number | null
  packageInferenceCount?: number
  packageInferenceAttempts?: number
  packageInferenceFailures?: number
  packageInferenceLastMs?: number | null
  packageInferenceP50Ms?: number | null
  packageInferenceP95Ms?: number | null
  lprInferenceCount?: number
  lprInferenceFailures?: number
  lprInferenceLastMs?: number | null
  lprInferenceP50Ms?: number | null
  lprInferenceP95Ms?: number | null
  decoderBackend?: string | null
  decoderAcceleration?: { requested: string; status: string | null; actual: string | null }
  inferenceProvider?: string | null
  modelReady?: boolean
  modelStatus?: {
    state?: string
    ready?: boolean
    provider?: string
    inferenceCount?: number
    inferenceFailures?: number
    lastInferMs?: number | null
    lastErrorType?: string | null
    acceleration?: {
      requestedProvider: string
      precision: string | null
      actualProvider: string
      fallbackReason: string | null
      recoveryState?: "not_requested" | "active" | "cpu_fallback" | "cpu_fallback_backoff" | "cpu_fallback_pending" | "recovering"
      gpuRetryScheduled?: boolean
      fallbackRetryAfterMs?: number | null
    }
  }
  analysisLagMs?: number
  frameCount?: number
  detectionCount?: number
  eventCount?: number
  smartDetectionDiagnostics?: {
    zonesSource: "default" | "explicit"
    zoneCount: number | null
    exclusionCount: number
    lastConfigurationChangeAt: string | null
    categories: Record<"person" | "vehicle" | "animal", {
      coverage: "all" | "partial" | "empty" | "unknown"
      reason: string
      lastRecognizedAt: string | null
      lastSentEnterAt: string | null
    }>
  }
  basicEventEvidence?: {
    supported: string[]
    enabled: string[]
    recognized: Record<string, number>
    sentEnter: Record<string, number>
    protectReceived: null
    recordingVerified: null
  }
  streamMismatch?: boolean | null
  streamMismatchFields?: Record<string, boolean> | null
  streamStructuralMismatch?: boolean | null
  streamAdvisoryFields?: Record<string, boolean> | null
}

export interface OnvifProfileDiscovery {
  status?: "not_requested" | "discovering" | "ready" | "partial" | "no_verified_profiles" | "unavailable"
  lastRefresh?: string | null
  lastSuccessfulRefresh?: string | null
  lastRefreshAttempt?: string | null
  refreshTrigger?: string | null
  nextScheduledRefresh?: string | null
  detectedChanges?: string[]
  cacheFresh?: boolean
  refreshInProgress?: boolean
  protectDeclared?: OnvifVideoParameters
  observedPaired?: OnvifVideoParameters | null
  profiles?: OnvifProfileOption[]
}

export interface AiPortStatus {
  enabled?: boolean
  connected?: boolean
  adopted?: boolean
  model?: string
  mac?: string
  licensePlateRecognition?: boolean
  lastError?: string | null
  totalSmartEvents?: number
  totalAudioEvents?: number
  totalFaces?: number
  totalPlates?: number
  totalPackages?: number
  detectorProvider?: string
  analysisDefaults?: {
    configured?: {
      detectFps?: number
      maxWidth?: number
      snapshotMaxWidth?: number
      packageEnabled?: boolean
      lprProvider?: "native" | "disabled"
    }
    effective?: {
      detectFps?: number
      maxWidth?: number
      snapshotMaxWidth?: number
      packageEnabled?: boolean
      lprProvider?: string
    }
  }
  profileRefreshSettings?: {
    refreshProfilesOnStartup?: boolean
    automaticProfileRefresh?: boolean
    profileRefreshIntervalSeconds?: number
    profileVerificationTimeoutSeconds?: number
    analysisActivationTimeoutSeconds?: number
    revalidateChangedProfiles?: boolean
  }
  objectDetector?: {
    state?: string
    ready?: boolean
    provider?: string
    inferenceCount?: number
    inferenceFailures?: number
    lastInferMs?: number | null
    lastErrorType?: string | null
  }
  audioVadEnabled?: boolean
  audioVad?: DetectorInfo
  audioClassifier?: DetectorInfo
  yamnet?: DetectorInfo
  packageDetector?: DetectorInfo
  packageDetection?: DetectorInfo
  packages?: DetectorInfo
  pairedCameras?: PairedCamera[]
}

/** Run health of one ONNX model, keyed by session label (e.g. "face:scrfd_2.5g"). */
export interface InferenceHealth {
  provider?: string
  requestedProvider?: string
  fellBack?: boolean
  fallbackReason?: string | null
  runs?: number
  failures?: number
  consecutiveFailures?: number
  failing?: boolean
  lastError?: string | null
  lastErrorAt?: number | null
  lastSuccessAt?: number | null
}

export interface KeystoneStatus {
  animalReview?: boolean
  animalReid?: { enabled: boolean; running?: boolean; loadError?: string | null }
  app?: string
  version?: string
  mac?: string
  advertiseIp?: string
  controllerHost?: string
  cameras?: Record<string, string | { name?: string }>
  acceleration?: AccelerationStatus
  control?: ControlStatus
  search?: SearchStatus
  searchDb?: SearchDbStatus
  worker?: WorkerStatus
  vision?: VisionStatus
  embeddings?: EmbeddingsStatus
  faces?: FacesStatus
  lpr?: LprStatus
  stt?: SttStatus
  enhance?: EnhanceStatus
  aiport?: AiPortStatus
  inference?: Record<string, InferenceHealth>
}

export interface Identity {
  name?: string
  source?: string
  kind?: string
  plate?: string
  viaClass?: string
  similarity?: number
  margin?: number
  fromCamera?: string
  secondsAgo?: number
}

export interface PlateRead {
  plate?: string
  text?: string
  confidence?: number
  detScore?: number
}

export interface FaceScan {
  framesScanned?: number
  detections?: number
  qualityFaces?: number
  rejectedReasons?: Record<string, number>
  matches?: { name?: string; similarity?: number; margin?: number }[]
  elapsedMs?: number
}

export interface FeedEvent {
  historyId?: number
  timestamp?: number
  kind?: string
  type?: string
  subtype?: string
  source?: string
  cameraId?: string
  cameraName?: string
  eventId?: string
  description?: string
  transcript?: string
  sttSegments?: number
  audioSeconds?: number
  audioType?: string
  audioAlarm?: string
  audioConfidence?: number
  leveldB?: number
  tags?: string[]
  identities?: Identity[]
  plates?: { plates?: PlateRead[]; elapsedMs?: number } | PlateRead[]
  faces?: FaceScan
  packageCount?: number
  indexedObjects?: number
  elapsedMs?: number
  captionSkipped?: string
  thumbnail?: string
  backend?: string
  [key: string]: unknown
}

export interface InitialPayload {
  generatedAt?: number
  demo?: { link?: string | null; queue?: FeedEvent[] } | null
  status?: KeystoneStatus
  events?: FeedEvent[]
  activity?: FeedEvent[]
}
