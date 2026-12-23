import { definePage } from "../../shared/routing/page-descriptor";

export const page = definePage({
  id: "P32",
  enabled: true,
  routes: [
    {
      path: "/model-qc",
      requiredCapabilities: ["dataset.read", "annotation_task.read"],
      navigation: {
        label: "模型质检",
        groupId: "production",
        order: 11,
        visibility: "discoverable",
      },
      lazy: () => import("./page"),
    },
  ],
});
export default page.routes;
