// Package v1alpha1 is the API: what people may ask for (spec) and what the controller has written down (status).
// The CRD in config/crd.yaml is generated from the comments in this file.
//
// +kubebuilder:object:generate=true
// +groupName=demo.lab
package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
)

// ReclaimPolicy says how the Pods of some Deployments leave a Spot node that is about to be taken away.
//
// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:shortName=rp
// +kubebuilder:printcolumn:name="Active",type=string,JSONPath=`.status.conditions[?(@.type=="Reclaiming")].status`
// +kubebuilder:printcolumn:name="Nodes",type=string,JSONPath=`.status.nodes[*].name`
// +kubebuilder:printcolumn:name="Displaced",type=string,JSONPath=`.status.workloads[*].displacedCount`
// +kubebuilder:printcolumn:name="Moved",type=string,JSONPath=`.status.workloads[*].moved`
// +kubebuilder:printcolumn:name="Ready",type=string,JSONPath=`.status.conditions[?(@.type=="Ready")].status`
type ReclaimPolicy struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   ReclaimPolicySpec   `json:"spec"`
	Status ReclaimPolicyStatus `json:"status,omitempty"`
}

// +kubebuilder:validation:XValidation:rule="self.workloads.all(w, w.longestRequestSeconds + self.preStopSeconds + 5 < 120)",message="preStopSeconds + longestRequestSeconds + 5 must stay below the 120 seconds that a Spot notice gives"
type ReclaimPolicySpec struct {
	// Karpenter NodePool whose nodes this policy looks at.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="nodePool cannot be changed, create another policy"
	NodePool string `json:"nodePool"`
	// How long a Pod keeps serving after its termination has started.
	// +kubebuilder:default=10
	// +kubebuilder:validation:Minimum=0
	PreStopSeconds int32 `json:"preStopSeconds,omitempty"`
	// Capacity types that temporary Pods prefer.
	// +kubebuilder:default={"on-demand"}
	// +kubebuilder:validation:MaxItems=2
	TemporaryPodsPrefer []CapacityType `json:"temporaryPodsPrefer,omitempty"`
	// +listType=map
	// +listMapKey=deployment
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=20
	Workloads []Workload `json:"workloads"`
}

// +kubebuilder:validation:Enum=spot;on-demand
type CapacityType string

type Workload struct {
	// Deployment in the namespace of the policy. Its selector must contain "role: main".
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=58
	Deployment string `json:"deployment"`
	// The longest request. The last moment to move a Pod follows from it.
	// +kubebuilder:validation:Minimum=0
	LongestRequestSeconds int32 `json:"longestRequestSeconds"`
	// How many Pods may be away at once when there is no reclaim. The controller makes and owns the PodDisruptionBudget.
	// +kubebuilder:default="25%"
	// +kubebuilder:validation:XIntOrString
	MaxUnavailable *intstr.IntOrString `json:"maxUnavailable,omitempty"`
}

type ReclaimPolicyStatus struct {
	// The spec that this status belongs to.
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`
	// Nodes with a notice right now.
	// +listType=map
	// +listMapKey=name
	Nodes []NoticedNode `json:"nodes,omitempty"`
	// +listType=map
	// +listMapKey=deployment
	Workloads []WorkloadStatus `json:"workloads,omitempty"`
	// +listType=map
	// +listMapKey=type
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}

type NoticedNode struct {
	Name string `json:"name"`
	// When EC2 gave the notice. Empty when the instance went away without one.
	NoticeTime *metav1.Time `json:"noticeTime,omitempty"`
}

type WorkloadStatus struct {
	Deployment string `json:"deployment"`
	// The Pods this incident takes away. Written BEFORE anything is done about them, and kept until the workload is whole
	// again. Everything else is worked out from this list and the Pods that exist.
	// +listType=map
	// +listMapKey=uid
	Displaced []DisplacedPod `json:"displaced,omitempty"`
	// For people. The controller never reads the two numbers below.
	DisplacedCount int32 `json:"displacedCount"`
	Moved          int32 `json:"moved"`
}

type DisplacedPod struct {
	UID  types.UID `json:"uid"`
	Name string    `json:"name"`
	Node string    `json:"node"`
}

// +kubebuilder:object:root=true
type ReclaimPolicyList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []ReclaimPolicy `json:"items"`
}

var GroupVersion = schema.GroupVersion{Group: "demo.lab", Version: "v1alpha1"}

func AddToScheme(s *runtime.Scheme) error {
	s.AddKnownTypes(GroupVersion, &ReclaimPolicy{}, &ReclaimPolicyList{})
	metav1.AddToGroupVersion(s, GroupVersion)
	return nil
}
