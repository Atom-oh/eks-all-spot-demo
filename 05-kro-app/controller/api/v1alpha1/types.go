// Package v1alpha1 is the API of ZoneRollout. The CRD in config/crd.yaml is generated from the comments in this file.
//
// +kubebuilder:object:generate=true
// +groupName=demo.lab
package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
)

// ZoneRollout decides which version each zone runs. It changes no Deployment: it only writes status.versions and
// status.canaryVersion, and kro puts these into the Deployments and the canary.
//
// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:shortName=zr
// +kubebuilder:printcolumn:name="Wanted",type=string,JSONPath=`.spec.version`
// +kubebuilder:printcolumn:name="Phase",type=string,JSONPath=`.status.phase`
// +kubebuilder:printcolumn:name="Zone",type=string,JSONPath=`.status.zone`
// +kubebuilder:printcolumn:name="Versions",type=string,JSONPath=`.status.versions`
// +kubebuilder:printcolumn:name="Message",type=string,JSONPath=`.status.message`
type ZoneRollout struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   ZoneRolloutSpec   `json:"spec"`
	Status ZoneRolloutStatus `json:"status,omitempty"`
}

type ZoneRolloutSpec struct {
	// The version that every zone should run in the end.
	// +kubebuilder:validation:MinLength=1
	Version string `json:"version"`
	// Zones in the order in which they get a new version. The Deployments are called <service>-<key>.
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=8
	// +listType=map
	// +listMapKey=key
	Zones []Zone `json:"zones"`
	// Services that move together. The canary of each is the Argo Rollout canary-<service>.
	// +kubebuilder:validation:MinItems=1
	Services []string `json:"services"`
	// A ReclaimPolicy in the same namespace. While it reports a reclaim no zone starts and no soak ends.
	// Errors while the Pods of a zone are being replaced count all the same.
	ReclaimPolicy string `json:"reclaimPolicy,omitempty"`
	// How long a zone has to run the new version without too many errors before the next one moves.
	// +kubebuilder:default=30
	// +kubebuilder:validation:Minimum=1
	SoakSeconds int32 `json:"soakSeconds,omitempty"`
	// The canary, and each zone, must be done within this time.
	// +kubebuilder:default=300
	// +kubebuilder:validation:Minimum=30
	TimeoutSeconds int32 `json:"timeoutSeconds,omitempty"`
	// +kubebuilder:default=2
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=100
	MaxErrorPercent int32  `json:"maxErrorPercent,omitempty"`
	Prometheus      string `json:"prometheus"`
	// PromQL for the share of failed requests, 0 to 1. $service, $version and $zone are replaced. No answer means "not known",
	// which never counts as good.
	ErrorQuery string `json:"errorQuery"`
}

type Zone struct {
	Key  string `json:"key"`
	Name string `json:"name"`
}

// +kubebuilder:validation:Enum=Stable;Canary;Waiting;Rolling;Soaking;RollingBack;RolledBack
type Phase string

const (
	Stable      Phase = "Stable"      // every zone runs spec.version
	Canary      Phase = "Canary"      // the canary runs it, no zone does
	Waiting     Phase = "Waiting"     // the next zone may move as soon as no reclaim is on
	Rolling     Phase = "Rolling"     // one zone replaces its Pods
	Soaking     Phase = "Soaking"     // that zone runs it, its errors are being watched
	RollingBack Phase = "RollingBack" // everything goes back to status.previous
	RolledBack  Phase = "RolledBack"  // spec.version was refused, the zones run what they ran before
)

type ZoneRolloutStatus struct {
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`
	Phase              Phase `json:"phase,omitempty"`
	// What each zone should run right now, by zone key. kro reads this.
	Versions map[string]string `json:"versions,omitempty"`
	// What the canary should run right now. kro reads this.
	CanaryVersion string `json:"canaryVersion,omitempty"`
	// The version this rollout is about, and what the zones ran before it. Written before the first zone moves.
	Target   string            `json:"target,omitempty"`
	Previous map[string]string `json:"previous,omitempty"`
	// The zone that is moving, and since when the current phase lasts.
	Zone  string       `json:"zone,omitempty"`
	Since *metav1.Time `json:"since,omitempty"`
	// The version that was refused. It is not tried again until spec.version changes.
	Rejected string `json:"rejected,omitempty"`
	Message  string `json:"message,omitempty"`
}

// +kubebuilder:object:root=true
type ZoneRolloutList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []ZoneRollout `json:"items"`
}

var GroupVersion = schema.GroupVersion{Group: "demo.lab", Version: "v1alpha1"}

func AddToScheme(s *runtime.Scheme) error {
	s.AddKnownTypes(GroupVersion, &ZoneRollout{}, &ZoneRolloutList{})
	metav1.AddToGroupVersion(s, GroupVersion)
	return nil
}
